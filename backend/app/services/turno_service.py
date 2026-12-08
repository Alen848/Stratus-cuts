from sqlalchemy import func, or_, and_
from sqlalchemy.orm import Session, joinedload
from app.models import Turno, TurnoServicio, Servicio, HorarioEmpleado
from app.services.horario_salon_service import get_horarios as get_salon_horarios
from app.services import webhook_service, sheets_service
from app.schemas.turno import TurnoCreate, TurnoUpdate
from datetime import timedelta, date, datetime, timezone
from fastapi import HTTPException
from app.services.pago_service import check_dia_abierto

# ─── Timezone Argentina ────────────────────────────────────────────────────────
ARG_TZ = timezone(timedelta(hours=-3))

# Estados que liberan el horario (no ocupan slot ni generan conflicto)
ESTADOS_LIBERAN_SLOT = ("cancelado", "expirado")

# Cada cuántos minutos se ofrece un turno de arranque cuando el servicio no
# define el suyo (ni pertenece a un evento especial con intervalo propio).
INTERVALO_DEFAULT = 60


def to_argentina_naive(dt: datetime) -> datetime:
    """Convierte cualquier datetime a hora Argentina sin timezone (naive)."""
    if dt.tzinfo is not None:
        return dt.astimezone(ARG_TZ).replace(tzinfo=None)
    return dt


def _check_empleado_vigente(db: Session, empleado_id: int, salon_id: int):
    """Corta si el profesional no es del salón o fue dado de baja."""
    from app.models.empleado import Empleado
    existe = db.query(Empleado.id).filter(
        Empleado.id == empleado_id,
        Empleado.salon_id == salon_id,
        Empleado.eliminado == False,
    ).first()
    if not existe:
        raise HTTPException(status_code=404, detail="Profesional no encontrado")


def expirar_turnos_vencidos(db: Session, salon_id: int = None) -> int:
    """
    Reservas online cuya seña no se pagó dentro del plazo (hold vencido) se
    ELIMINAN: nunca se concretaron, no son turnos, no deben aparecer en el admin.
    También limpia 'expirado' heredados. Nunca borra un turno con pago aprobado.
    Idempotente y barato; se llama al listar turnos, reservar y ver disponibilidad.
    """
    from app.models.pago import Pago

    ahora = datetime.now(ARG_TZ).replace(tzinfo=None)
    q = db.query(Turno).filter(
        or_(
            and_(
                Turno.estado == "pendiente_pago",
                Turno.expira_en.isnot(None),
                Turno.expira_en < ahora,
            ),
            Turno.estado == "expirado",
        )
    )
    if salon_id is not None:
        q = q.filter(Turno.salon_id == salon_id)

    eliminados = 0
    for t in q.all():
        # Defensa: jamás borrar un turno que tenga plata cobrada
        if db.query(Pago).filter(Pago.turno_id == t.id, Pago.estado == "aprobada").first():
            continue
        # Para marketing es una "consulta perdida": dejarla en el Sheet antes de borrarla
        sheets_service.sync_turno(db, t, "reserva.abandonada", estado_forzado="abandonada")
        # Armar la fila cargó turno.servicios/pagos: descartarlos para que el
        # db.delete(t) de abajo no intente desvincular filas ya borradas
        # (StaleDataError, mismo problema que en delete_turno).
        db.expire(t, ["servicios", "pagos"])
        db.query(TurnoServicio).filter(TurnoServicio.turno_id == t.id).delete(synchronize_session=False)
        db.query(Pago).filter(Pago.turno_id == t.id).delete(synchronize_session=False)
        db.delete(t)
        eliminados += 1
    if eliminados:
        db.commit()
    return eliminados


# ─── CRUD básico ───────────────────────────────────────────────────────────────

def _attach_saldo(turno: Turno) -> Turno:
    """Adjunta total/pagado/saldo al turno (atributos transitorios para el schema)."""
    if turno.monto_total is not None:
        total = float(turno.monto_total)
    else:
        total = sum((ts.precio_unitario or 0.0) * (ts.cantidad or 1) for ts in turno.servicios)
    pagado = sum(p.monto for p in turno.pagos if p.estado == "aprobada")
    turno.total_turno  = round(total, 2)
    turno.total_pagado = round(pagado, 2)
    turno.saldo        = round(total - pagado, 2)
    return turno


def get_turno(db: Session, turno_id: int, salon_id: int):
    turno = db.query(Turno).options(
        joinedload(Turno.cliente),
        joinedload(Turno.empleado),
        joinedload(Turno.pagos),
        joinedload(Turno.servicios).joinedload(TurnoServicio.servicio)
    ).filter(Turno.id == turno_id, Turno.salon_id == salon_id).first()
    return _attach_saldo(turno) if turno else None


def get_turnos(db: Session, salon_id: int, skip: int = 0, limit: int = 100):
    # Limpiar reservas online no pagadas (no son turnos) antes de listar
    expirar_turnos_vencidos(db, salon_id)
    turnos = db.query(Turno).options(
        joinedload(Turno.cliente),
        joinedload(Turno.empleado),
        joinedload(Turno.pagos),
        joinedload(Turno.servicios).joinedload(TurnoServicio.servicio)
    ).filter(
        Turno.salon_id == salon_id,
        # Ocultar reservas online en curso/no pagadas: solo turnos en firme
        ~Turno.estado.in_(("pendiente_pago", "expirado")),
    # Orden fijo: sin ORDER BY, paginar con offset/limit puede repetir o
    # saltear turnos entre páginas.
    ).order_by(Turno.id).offset(skip).limit(limit).all()
    return [_attach_saldo(t) for t in turnos]


def _check_horario_salon(db: Session, salon_id: int, fecha_hora: datetime):
    """Valida que el turno esté dentro del horario del salón configurado."""
    dia_semana = fecha_hora.weekday()  # 0=Lunes...6=Domingo
    salon_horarios = {h.dia_semana: h for h in get_salon_horarios(db, salon_id)}
    horario = salon_horarios.get(dia_semana)
    if horario is None:
        return  # No debería ocurrir con get_salon_horarios, pero por seguridad
    if not horario.activo:
        raise HTTPException(status_code=400, detail="El salón está cerrado ese día.")
    hora_turno = fecha_hora.time()
    if hora_turno < horario.hora_apertura or hora_turno >= horario.hora_cierre:
        raise HTTPException(
            status_code=400,
            detail=f"El turno cae fuera del horario del salón ({horario.hora_apertura.strftime('%H:%M')} – {horario.hora_cierre.strftime('%H:%M')}).",
        )


def create_turno(db: Session, turno: TurnoCreate, salon_id: int, sincronizar_sheet: bool = True):
    """
    `sincronizar_sheet=False` lo usa la reserva pública, que completa los montos
    de la seña después de crear el turno y recién ahí lo manda al Sheet.
    """
    # 0. Liberar holds de seña vencidos antes de chequear conflictos
    expirar_turnos_vencidos(db, salon_id)

    _check_empleado_vigente(db, turno.empleado_id, salon_id)

    # 1. Verificar si el día ya está cerrado
    nuevo_inicio = to_argentina_naive(turno.fecha_hora)
    check_dia_abierto(db, salon_id, nuevo_inicio.date())
    _check_horario_salon(db, salon_id, nuevo_inicio)

    # 2. Obtener servicios y calcular duración
    servicios_db = db.query(Servicio).filter(
        Servicio.id.in_(turno.servicios_ids),
        Servicio.salon_id == salon_id,
    ).all()

    total_duracion = sum(s.duracion_minutos for s in servicios_db)
    if total_duracion == 0:
        total_duracion = turno.duracion if turno.duracion > 0 else 30

    nuevo_fin    = nuevo_inicio + timedelta(minutes=total_duracion)
    dia_del_turno = nuevo_inicio.date()

    # 2b. El turno no puede terminar después del cierre del salón (defensa de fondo:
    # la disponibilidad ya no ofrece esos horarios, pero esto cubre llamadas directas).
    salon_horarios = {h.dia_semana: h for h in get_salon_horarios(db, salon_id)}
    h_dia = salon_horarios.get(nuevo_inicio.weekday())
    if h_dia is not None and h_dia.activo and nuevo_fin.date() == dia_del_turno and nuevo_fin.time() > h_dia.hora_cierre:
        raise HTTPException(
            status_code=400,
            detail=f"El servicio ({total_duracion} min) no entra antes del cierre "
                   f"({h_dia.hora_cierre.strftime('%H:%M')}). Elegí un horario más temprano.",
        )

    # 3. Verificar conflictos de empleado
    turnos_empleado = db.query(Turno).filter(
        Turno.salon_id == salon_id,
        Turno.empleado_id == turno.empleado_id,
        ~Turno.estado.in_(ESTADOS_LIBERAN_SLOT),
        func.date(Turno.fecha_hora) == dia_del_turno,
    ).all()

    for t in turnos_empleado:
        t_inicio = to_argentina_naive(t.fecha_hora)
        t_fin = t_inicio + timedelta(minutes=t.duracion)
        if nuevo_inicio < t_fin and nuevo_fin > t_inicio:
            raise HTTPException(status_code=400, detail="El profesional ya tiene un turno en ese horario.")

    # Verificar conflictos de cliente
    if turno.cliente_id is not None:
        turnos_cliente = db.query(Turno).filter(
            Turno.salon_id == salon_id,
            Turno.cliente_id == turno.cliente_id,
            ~Turno.estado.in_(ESTADOS_LIBERAN_SLOT),
            func.date(Turno.fecha_hora) == dia_del_turno,
        ).all()
        for t in turnos_cliente:
            t_inicio = to_argentina_naive(t.fecha_hora)
            t_fin = t_inicio + timedelta(minutes=t.duracion)
            if nuevo_inicio < t_fin and nuevo_fin > t_inicio:
                raise HTTPException(status_code=400, detail="El cliente ya tiene otro turno en ese horario.")

    # 4. Crear turno
    db_turno = Turno(
        salon_id=salon_id,
        fecha_hora=nuevo_inicio,
        duracion=total_duracion,
        estado=turno.estado,
        metodo_pago=turno.metodo_pago,
        observaciones=turno.observaciones,
        cliente_id=turno.cliente_id,
        empleado_id=turno.empleado_id,
        creado_en=datetime.now(ARG_TZ).replace(tzinfo=None),
    )
    db.add(db_turno)
    db.flush()

    for servicio in servicios_db:
        db.add(TurnoServicio(
            turno_id=db_turno.id,
            servicio_id=servicio.id,
            cantidad=1,
            precio_unitario=servicio.precio,
        ))

    db.commit()
    db.refresh(db_turno)

    # Webhook: solo turnos en firme (los pendiente_pago son efímeros hasta que se paga)
    if db_turno.estado not in ("pendiente_pago", "expirado"):
        webhook_service.emit(db, salon_id, "turno.creado", webhook_service.turno_payload(db_turno))
    if sincronizar_sheet:
        sheets_service.sync_turno(db, db_turno, "turno.creado")
    return db_turno


def update_turno(db: Session, turno_id: int, turno_update: TurnoUpdate, salon_id: int):
    db_turno = get_turno(db, turno_id, salon_id)
    if not db_turno:
        return None

    update_data = turno_update.model_dump(exclude_unset=True)

    # Si el día está cerrado, solo permitimos cambiar el estado a 'cancelado'
    # y nada más. Si se intenta cambiar otra cosa, check_dia_abierto lanzará error.
    # Cambiar solo el estado a cancelado/no_show (no vino) no requiere día abierto
    solo_estado_terminal = len(update_data) == 1 and update_data.get("estado") in ("cancelado", "no_show")

    if not solo_estado_terminal:
        check_dia_abierto(db, salon_id, db_turno.fecha_hora.date())

    if "fecha_hora" in update_data and update_data["fecha_hora"]:
        nueva_fecha = to_argentina_naive(update_data["fecha_hora"])
        check_dia_abierto(db, salon_id, nueva_fecha.date())
        _check_horario_salon(db, salon_id, nueva_fecha)
        update_data["fecha_hora"] = nueva_fecha

    if update_data.get("empleado_id") not in (None, db_turno.empleado_id):
        _check_empleado_vigente(db, update_data["empleado_id"], salon_id)

    # Verificar conflictos de horario si cambia fecha_hora o empleado_id
    if "fecha_hora" in update_data or "empleado_id" in update_data:
        fecha_final    = update_data.get("fecha_hora", to_argentina_naive(db_turno.fecha_hora))
        empleado_final = update_data.get("empleado_id", db_turno.empleado_id)
        duracion_final = db_turno.duracion
        fin_final      = fecha_final + timedelta(minutes=duracion_final)
        dia_final      = fecha_final.date()

        turnos_empleado = db.query(Turno).filter(
            Turno.salon_id == salon_id,
            Turno.empleado_id == empleado_final,
            ~Turno.estado.in_(ESTADOS_LIBERAN_SLOT),
            Turno.id != turno_id,
            func.date(Turno.fecha_hora) == dia_final,
        ).all()

        for t in turnos_empleado:
            t_inicio = to_argentina_naive(t.fecha_hora)
            t_fin    = t_inicio + timedelta(minutes=t.duracion)
            if fecha_final < t_fin and fin_final > t_inicio:
                raise HTTPException(
                    status_code=400,
                    detail="El profesional ya tiene un turno en ese horario.",
                )

    if "servicios_ids" in update_data:
        db.query(TurnoServicio).filter(TurnoServicio.turno_id == turno_id).delete()
        nueva_duracion = 0
        for s_id in update_data["servicios_ids"]:
            srv = db.query(Servicio).filter(
                Servicio.id == s_id,
                Servicio.salon_id == salon_id,
            ).first()
            if srv:
                db.add(TurnoServicio(turno_id=turno_id, servicio_id=s_id, cantidad=1, precio_unitario=srv.precio))
                nueva_duracion += srv.duracion_minutos
        if nueva_duracion > 0:
            db_turno.duracion = nueva_duracion
        del update_data["servicios_ids"]

    estado_anterior = db_turno.estado
    nuevo_estado = update_data.get("estado", estado_anterior)
    if nuevo_estado != estado_anterior:
        db_turno.cancelado_en = (
            datetime.now(ARG_TZ).replace(tzinfo=None) if nuevo_estado == "cancelado" else None
        )

    for field, value in update_data.items():
        setattr(db_turno, field, value)

    db.commit()
    db.refresh(db_turno)

    webhook_service.emit(db, salon_id, "turno.actualizado", webhook_service.turno_payload(db_turno))
    sheets_service.sync_turno(
        db, db_turno,
        f"turno.{nuevo_estado}" if nuevo_estado != estado_anterior else "turno.actualizado",
    )
    return db_turno


def delete_turno(db: Session, turno_id: int, salon_id: int):
    from app.models.pago import Pago
    from app.models.comprobante import Comprobante

    db_turno = db.query(Turno).filter(
        Turno.id == turno_id,
        Turno.salon_id == salon_id,
    ).first()
    if db_turno:
        # Proteger la caja: un turno con pagos aprobados (ej. seña) NO se borra,
        # porque borraría el ingreso. Para esos casos se cancela.
        tiene_pago = db.query(Pago).filter(
            Pago.turno_id == turno_id,
            Pago.estado == "aprobada",
        ).first()
        if tiene_pago:
            raise HTTPException(
                status_code=400,
                detail="Este turno tiene pagos registrados (seña/cobro). Cancelalo en lugar de eliminarlo.",
            )
        # Armar el payload del webhook ANTES de borrar (después ya no existe)
        payload = webhook_service.turno_payload(db_turno)
        sheets_service.sync_turno(db, db_turno, "turno.eliminado", estado_forzado="eliminado")
        # Eliminar registros hijos y el turno en bloque. Se usa delete() por query
        # (no db.delete(db_turno)) a propósito: como el payload cargó la relación
        # turno.servicios, un delete ORM del turno intentaría "desvincular" esos
        # servicios (turno_id = NULL) sobre filas ya borradas → StaleDataError.
        db.query(TurnoServicio).filter(TurnoServicio.turno_id == turno_id).delete(
            synchronize_session=False
        )
        db.query(Pago).filter(Pago.turno_id == turno_id).delete(
            synchronize_session=False
        )
        db.query(Comprobante).filter(Comprobante.turno_id == turno_id).delete(
            synchronize_session=False
        )
        db.query(Turno).filter(Turno.id == turno_id).delete(
            synchronize_session=False
        )
        db.commit()
        webhook_service.emit(db, salon_id, "turno.eliminado", payload)
    return db_turno


def confirmar_sena_transferencia(db: Session, turno_id: int, salon_id: int):
    """
    La secretaria confirma que la seña por transferencia se acreditó.
    Registra el ingreso en Caja (método Transferencia), pone el turno en
    'confirmado' y dispara el email de confirmación. Idempotente.
    """
    from app.models.pago import Pago
    from app.services import email_service

    turno = get_turno(db, turno_id, salon_id)
    if not turno:
        return None

    # Idempotencia: ya estaba confirmada
    if turno.sena_estado == "pagada":
        return turno

    if (turno.metodo_pago or "").lower() != "transferencia" or (turno.monto_sena or 0) <= 0:
        raise HTTPException(
            status_code=400,
            detail="Este turno no tiene una seña por transferencia pendiente.",
        )

    ahora = datetime.now(ARG_TZ).replace(tzinfo=None)
    db.add(Pago(
        turno_id=turno.id,
        monto=turno.monto_sena or 0,
        metodo_pago="Transferencia",
        tipo="sena",
        estado="aprobada",
        observaciones="Seña por transferencia (confirmada por el local)",
        fecha_pago=ahora,
    ))
    turno.estado      = "confirmado"
    turno.sena_estado = "pagada"
    turno.expira_en   = None
    db.commit()
    db.refresh(turno)

    webhook_service.emit(db, salon_id, "turno.confirmado", webhook_service.turno_payload(turno))
    sheets_service.sync_turno(db, turno, "sena.pagada", detalle=f"Transferencia ${turno.monto_sena or 0}")
    email_service.enviar_confirmacion_turno(db, turno)
    return turno


# ─── Disponibilidad Semanal ──────────────────────────────────────────────────

def get_intervalo_servicio(db: Session, servicio_id: int, salon_id: int, servicios_ids=None) -> int:
    """
    Cada cuántos minutos se ofrece un turno de arranque.

    Por servicio: manda el que se le cargó al servicio. Si no tiene: si el
    salón eligió "según la duración", cada `duracion_minutos`; si no, el de la
    jornada (categoría evento); si no, 60 (como siempre). Con varios servicios elegidos se usa el intervalo MÁS LARGO, para
    respetar al que el salón quiere solo en horarios más espaciados.

    Se resuelve en el backend a propósito y no se acepta como parámetro del
    cliente, para que nadie pueda pedir un intervalo arbitrario.
    """
    ids = set(servicios_ids or [])
    if servicio_id:
        ids.add(servicio_id)
    if not ids:
        return INTERVALO_DEFAULT
    servicios = db.query(Servicio).filter(
        Servicio.id.in_(ids),
        Servicio.salon_id == salon_id,
    ).all()
    from app.models.config_salon import ConfigSalon

    segun_duracion = bool(db.query(ConfigSalon.intervalo_segun_duracion).filter(
        ConfigSalon.salon_id == salon_id,
    ).scalar())
    intervalos = []
    for servicio in servicios:
        jornada = servicio.categoria.intervalo_minutos if servicio.categoria else None
        por_duracion = (servicio.duracion_minutos or None) if segun_duracion else None
        intervalos.append(servicio.intervalo_minutos or por_duracion or jornada or INTERVALO_DEFAULT)
    return max(intervalos) if intervalos else INTERVALO_DEFAULT


def validar_hora_limite(db: Session, empleado_id: int, servicios_ids, fecha_hora: datetime, duracion: int):
    """El turno tiene que terminar antes de la hora tope del profesional para esos servicios."""
    from app.services.servicio_service import hora_limite_empleado

    limite = hora_limite_empleado(db, empleado_id, servicios_ids)
    if limite is None:
        return
    fin = fecha_hora + timedelta(minutes=duracion or 0)
    if fin > datetime.combine(fecha_hora.date(), limite):
        raise HTTPException(
            status_code=400,
            detail=f"Ese profesional atiende este servicio solo hasta las {limite.strftime('%H:%M')}. Elegí un horario más temprano u otro profesional.",
        )


def get_horarios_semanales(
    db: Session, empleado_id: int, fecha_inicio: date, salon_id: int,
    duracion: int = None, intervalo: int = None, servicios_ids=None,
):
    from app.services.servicio_service import hora_limite_empleado

    _check_empleado_vigente(db, empleado_id, salon_id)
    # Tope horario que el salón le puso al profesional para estos servicios
    hora_limite = hora_limite_empleado(db, empleado_id, servicios_ids)

    # Liberar holds de seña vencidos para que no aparezcan como ocupados
    expirar_turnos_vencidos(db, salon_id)

    resultado = {}
    horarios_laborales = db.query(HorarioEmpleado).filter(
        HorarioEmpleado.empleado_id == empleado_id,
    ).all()
    config_dias = {h.dia_semana: h for h in horarios_laborales}

    # Horarios del salón (con defaults si no hay configuración guardada)
    salon_dias = {h.dia_semana: h for h in get_salon_horarios(db, salon_id)}

    for i in range(7):
        fecha_actual = fecha_inicio + timedelta(days=i)
        dia_semana   = fecha_actual.weekday()

        # Si el salón tiene configurado ese día como cerrado → sin slots
        salon_dia = salon_dias.get(dia_semana)
        if salon_dia is not None and not salon_dia.activo:
            resultado[fecha_actual.isoformat()] = []
            continue

        # Determinar el rango horario efectivo:
        # - Si el empleado tiene config propia → intersectar con salón
        # - Si no tiene config → usar el horario del salón directamente
        if dia_semana in config_dias:
            config = config_dias[dia_semana]
            hora_inicio_efectiva = config.hora_inicio
            hora_fin_efectiva    = config.hora_fin
            if salon_dia is not None:
                hora_inicio_efectiva = max(hora_inicio_efectiva, salon_dia.hora_apertura)
                hora_fin_efectiva    = min(hora_fin_efectiva,    salon_dia.hora_cierre)
        elif salon_dia is not None:
            # Sin horario propio → heredar del salón
            hora_inicio_efectiva = salon_dia.hora_apertura
            hora_fin_efectiva    = salon_dia.hora_cierre
        else:
            resultado[fecha_actual.isoformat()] = []
            continue

        if hora_limite is not None:
            hora_fin_efectiva = min(hora_fin_efectiva, hora_limite)

        if hora_inicio_efectiva >= hora_fin_efectiva:
            resultado[fecha_actual.isoformat()] = []
            continue

        slots  = []
        actual = datetime.combine(fecha_actual, hora_inicio_efectiva)
        fin    = datetime.combine(fecha_actual, hora_fin_efectiva)

        turnos_dia = db.query(Turno).filter(
            Turno.salon_id == salon_id,
            Turno.empleado_id == empleado_id,
            ~Turno.estado.in_(ESTADOS_LIBERAN_SLOT),
            func.date(Turno.fecha_hora) == fecha_actual,
        ).all()

        # Granularidad de inicio: 1 hora por defecto, o lo que defina el evento.
        INTERVALO = intervalo if (intervalo and intervalo > 0) else INTERVALO_DEFAULT
        # La ventana a chequear = duración del servicio elegido (si no vino, 1 hora).
        # Así un horario solo está "libre" si entra el servicio COMPLETO sin pisar
        # otro turno, y no se ofrecen horarios que terminarían pasado el cierre.
        ventana = duracion if (duracion and duracion > 0) else INTERVALO
        while actual + timedelta(minutes=ventana) <= fin:
            slot_fin = actual + timedelta(minutes=ventana)
            turno_existente = None
            for t in turnos_dia:
                t_inicio = to_argentina_naive(t.fecha_hora)
                t_fin    = t_inicio + timedelta(minutes=t.duracion)
                if actual < t_fin and slot_fin > t_inicio:
                    turno_existente = t
                    break

            slots.append({
                "hora":        actual.strftime("%H:%M"),
                "disponible":  turno_existente is None,
                "fecha_hora":  actual.isoformat(),
                "cliente":     f"{turno_existente.cliente.nombre} {turno_existente.cliente.apellido}" if turno_existente and turno_existente.cliente else None,
                "profesional": turno_existente.empleado.nombre if turno_existente else None,
                "servicio":    ", ".join([ts.servicio.nombre for ts in turno_existente.servicios]) if turno_existente else None,
            })
            actual += timedelta(minutes=INTERVALO)
        resultado[fecha_actual.isoformat()] = slots
    return resultado


# ─── Recordatorios WhatsApp ──────────────────────────────────────────────────

def get_recordatorios(
    db: Session,
    salon_id: int,
    horas_pre: int = 24,
    dias_retorno_desde: int = 20,
    dias_retorno_hasta: int = 25,
) -> dict:
    """
    Retorna dos listas:
    - proximos: turnos pendientes/confirmados dentro de las próximas `horas_pre` horas
                con reminder_pre_sent = False
    - retorno:  turnos completados entre `dias_retorno_desde` y `dias_retorno_hasta` días atrás
                con reminder_retorno_sent = False
    """
    # Usar hora Argentina naive para comparar con los turnos guardados como naive ARG
    ahora = datetime.now(ARG_TZ).replace(tzinfo=None)

    # ── Próximos ──────────────────────────────────────────────────────────────
    limite = ahora + timedelta(hours=horas_pre)
    proximos_db = db.query(Turno).options(
        joinedload(Turno.cliente),
        joinedload(Turno.empleado),
        joinedload(Turno.servicios).joinedload(TurnoServicio.servicio),
    ).filter(
        Turno.salon_id == salon_id,
        Turno.estado.in_(["pendiente", "confirmado"]),
        # Sin la seña acreditada el turno no está firme: no se le recuerda al
        # cliente un turno que todavía no pagó.
        Turno.sena_estado != "pendiente",
        Turno.fecha_hora >= ahora,
        Turno.fecha_hora <= limite,
        Turno.reminder_pre_sent == False,
    ).order_by(Turno.fecha_hora).all()

    # ── Retorno ───────────────────────────────────────────────────────────────
    desde = ahora - timedelta(days=dias_retorno_hasta)
    hasta = ahora - timedelta(days=dias_retorno_desde)
    retorno_db = db.query(Turno).options(
        joinedload(Turno.cliente),
        joinedload(Turno.empleado),
        joinedload(Turno.servicios).joinedload(TurnoServicio.servicio),
    ).filter(
        Turno.salon_id == salon_id,
        Turno.estado == "completado",
        Turno.fecha_hora >= desde,
        Turno.fecha_hora <= hasta,
        Turno.reminder_retorno_sent == False,
    ).order_by(Turno.fecha_hora).all()

    def _build(turno, tipo):
        dias = int((ahora - turno.fecha_hora).days) if tipo == "retorno" else None
        return {
            "turno_id":        turno.id,
            "tipo":            tipo,
            "cliente_nombre":  f"{turno.cliente.nombre} {turno.cliente.apellido or ''}".strip() if turno.cliente else "Sin nombre",
            "cliente_phone":   turno.cliente.telefono if turno.cliente else None,
            "empleado_nombre": turno.empleado.nombre if turno.empleado else "—",
            "fecha_hora":      turno.fecha_hora,
            "servicios":       [ts.servicio.nombre for ts in turno.servicios if ts.servicio],
            "dias_desde":      dias,
        }

    return {
        "proximos": [_build(t, "pre")     for t in proximos_db],
        "retorno":  [_build(t, "retorno") for t in retorno_db],
    }


def mark_reminder_sent(db: Session, turno_id: int, tipo: str, salon_id: int):
    """Marca el recordatorio como enviado. tipo = 'pre' | 'retorno'"""
    turno = db.query(Turno).filter(
        Turno.id == turno_id,
        Turno.salon_id == salon_id,
    ).first()
    if not turno:
        raise HTTPException(status_code=404, detail="Turno no encontrado.")

    ahora = datetime.now(ARG_TZ).replace(tzinfo=None)
    if tipo == "pre":
        turno.reminder_pre_sent    = True
        turno.reminder_pre_sent_at = ahora
    elif tipo == "retorno":
        turno.reminder_retorno_sent    = True
        turno.reminder_retorno_sent_at = ahora
    else:
        raise HTTPException(status_code=422, detail="tipo debe ser 'pre' o 'retorno'.")

    db.commit()
    return {"ok": True}
