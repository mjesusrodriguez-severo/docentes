import os
import re
from collections import defaultdict
from pathlib import Path

import pytz
from reportlab.lib.enums import TA_LEFT
from flask import Blueprint, render_template, request, redirect, url_for, flash, jsonify, abort, current_app, send_file, make_response
from flask_login import login_required, current_user
from reportlab.lib.units import cm
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Image, HRFlowable, Frame
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib import colors
from sqlalchemy.orm import joinedload, selectinload
import unicodedata

from .models import Alumno, Grupo, Responsable, AlumnoResponsable, Usuario, Amonestacion, ReservaSala, \
    ReservaInformatica, Sustitucion, Ubicacion, Dispositivo, dispositivos_reservados, Incidencia, \
    IncidenciaMantenimiento, InformeAlumno, InformeFaltas, ComentarioIncidencia, Expulsion
from . import db
from datetime import datetime, date, timedelta
from pytz import timezone
from flask_mail import Message
from . import mail
import io

from werkzeug.utils import secure_filename

from .utils.decoradores import rol_requerido
from .utils.drive import subir_archivo_a_drive
from .utils.google_auth import build_drive_service
from .utils.incidencias import enviar_correo_incidencia, enviar_correo_comentario_incidencia
from .utils.reservas import render_calendario_espacio, enviar_correo_reserva_espacio, enviar_correo_reserva_material, \
    render_calendario_espacio_primaria
from .utils.sms import enviar_sms_esendex, enviar_sms_amonestacion_utils, enviar_sms_twilio

import pandas as pd

from flask import send_file
from io import BytesIO
from openpyxl import Workbook
from openpyxl.styles import PatternFill, Font

from .utils.whatsapp import enviar_sustitucion_whatsapp, enviar_amonestacion_whatsapp, \
    enviar_whatsapp_sustitucion_twilio

try:
    from zoneinfo import ZoneInfo
except ImportError:
    from backports.zoneinfo import ZoneInfo

main_bp = Blueprint('main', __name__)
# Hora actual en España
fecha_espana = datetime.now(ZoneInfo("Europe/Madrid"))

@main_bp.route("/")
def index():
    if current_user.is_authenticated:
        return redirect(url_for("main.dashboard"))  # SIEMPRE a dashboard()
    return render_template("login.html")

@main_bp.route("/dashboard")
@login_required
def dashboard():
    hoy = date.today()
    print("hoy es:", hoy)
    if current_user.rol == "tic":
        ultimas_incidencias = Incidencia.query.order_by(Incidencia.fecha_hora.desc()).limit(5).all()

        ultimas_reservas_portatiles = ReservaInformatica.query.filter(
            ReservaInformatica.fecha == hoy,
            ReservaInformatica.tipo_equipo == 'portátil'
        ).order_by(ReservaInformatica.franja_horaria).all()
        # 🔧 Añade esto para filtrar incidencias pendientes
        incidencias_pendientes = Incidencia.query.filter(Incidencia.estado == 'Activa').order_by(Incidencia.fecha_hora.desc()).limit(5).all()

        return render_template("admin_dashboard.html",
                               ultimas_incidencias=ultimas_incidencias,
                               ultimas_reservas_portatiles=ultimas_reservas_portatiles,
                               incidencias_pendientes=incidencias_pendientes)

    # Sustituciones
    if current_user.rol == "jefatura":
        mis_sustituciones = Sustitucion.query.filter(Sustitucion.fecha >= hoy).order_by(Sustitucion.fecha).all()
    else:
        mis_sustituciones = Sustitucion.query.filter(
            Sustitucion.sustituto_id == current_user.id,
            Sustitucion.fecha >= hoy
        ).order_by(Sustitucion.fecha).all()

    # Reservas
    reservas_sala = ReservaSala.query.filter(
        ReservaSala.usuario_id == current_user.id,
        ReservaSala.fecha >= hoy
    ).order_by(ReservaSala.fecha).all()

    reservas_tic = ReservaInformatica.query.filter(
        ReservaInformatica.usuario_id == current_user.id,
        ReservaInformatica.fecha >= hoy
    ).order_by(ReservaInformatica.fecha).all()

    # Amonestaciones
    grupo_tutoria = Grupo.query.filter_by(tutor_id=current_user.id).first()
    es_tutor = grupo_tutoria is not None

    if current_user.rol == "jefatura":
        amonestaciones_personales = Amonestacion.query.order_by(Amonestacion.fecha.desc()).limit(5).all()
        amonestaciones_tutoria = []
    else:
        amonestaciones_personales = Amonestacion.query.filter(
            Amonestacion.profesor_id == current_user.id
        ).order_by(Amonestacion.fecha.desc()).limit(5).all()

        if es_tutor:
            # IDs de alumnos del grupo que tutoriza
            alumnos_tutoria_ids = [a.id for a in Alumno.query.filter_by(grupo_id=grupo_tutoria.id).all()]
            amonestaciones_tutoria = Amonestacion.query.filter(
                Amonestacion.alumno_id.in_(alumnos_tutoria_ids)
            ).order_by(Amonestacion.fecha.desc()).limit(5).all()
        else:
            amonestaciones_tutoria = []

    return render_template("dashboard.html",
                           sustituciones=mis_sustituciones,
                           reservas_sala=reservas_sala,
                           reservas_tic=reservas_tic,
                           amonestaciones_personales=amonestaciones_personales,
                           amonestaciones_tutoria=amonestaciones_tutoria,
                           num_sustituciones=len(mis_sustituciones),
                           num_reservas_sala=len(reservas_sala),
                           num_reservas_tic=len(reservas_tic),
                           num_amonestaciones=len(amonestaciones_personales) + len(amonestaciones_tutoria),
                           es_tutor=es_tutor,
                           nombre_grupo_tutoria=grupo_tutoria.nombre if es_tutor else None)

# ╔════════════════════════════════════════════════════════════════════════╗
# ║                            RUTAS DE USUARIOS                           ║
# ╚════════════════════════════════════════════════════════════════════════╝

@main_bp.route("/usuarios")
@login_required
@rol_requerido("tic", "jefatura")
def listar_usuarios():
    usuarios = Usuario.query.filter(Usuario.archivado == False).all()
    return render_template("usuarios/listar_usuarios.html", usuarios=usuarios)

@main_bp.route("/usuarios/nuevo", methods=["GET", "POST"])
@login_required
@rol_requerido("tic")
def nuevo_usuario():
    if request.method == "POST":
        email = request.form["email"]
        correoeduceuta = request.form.get("correoeduceuta") or None
        nombre = request.form["nombre"]
        rol = request.form["rol"]
        telefono = request.form["telefono"]

        nuevo = Usuario(email=email, correoeduceuta=correoeduceuta, nombre=nombre, rol=rol, telefono=telefono)
        db.session.add(nuevo)
        db.session.commit()
        flash("Usuario añadido correctamente.")
        return redirect(url_for("main.listar_usuarios"))

    return render_template("usuarios/nuevo_usuario.html")

@main_bp.route("/usuarios/editar/<int:usuario_id>", methods=["GET", "POST"])
@login_required
@rol_requerido("tic", "jefatura")
def editar_usuario(usuario_id):
    usuario = Usuario.query.get_or_404(usuario_id)

    if request.method == "POST":
        usuario.nombre = request.form["nombre"]
        usuario.rol = request.form["rol"]
        usuario.telefono = request.form["telefono"]
        usuario.correoeduceuta = request.form.get("correoeduceuta") or None
        usuario.enlace_materiales = request.form.get("enlace_materiales")

        db.session.commit()
        flash("Usuario actualizado correctamente.")
        return redirect(url_for("main.listar_usuarios"))

    return render_template("usuarios/editar_usuario.html", usuario=usuario)

@main_bp.route("/usuarios/eliminar/<int:usuario_id>", methods=["POST"])
@login_required
@rol_requerido("tic")
def eliminar_usuario(usuario_id):
    usuario = Usuario.query.get_or_404(usuario_id)
    # En lugar de eliminar el usuario, lo archivamos (para que no de conflicto con las amonestaciones)
    usuario.archivado = True
    db.session.commit()
    flash("Usuario archivado correctamente.")
    return redirect(url_for("main.listar_usuarios"))

# ╔════════════════════════════════════════════════════════════════════════╗
# ║                            RUTAS DE ALUMNOS                            ║
# ╚════════════════════════════════════════════════════════════════════════╝

@main_bp.route("/alumnos")
@main_bp.route("/alumnos/<int:grupo_id>")
@login_required
def listar_alumnos(grupo_id=None):
    from .models import Grupo, Alumno
    grupos = Grupo.query.order_by(Grupo.orden).all()
    grupo_seleccionado = None
    alumnos = []
    alumnos_archivados = []

    if grupo_id:
        grupo_seleccionado = Grupo.query.get_or_404(grupo_id)
        alumnos = Alumno.query.filter_by(
            grupo_id=grupo_id,
            activo=True
        ).order_by(Alumno.apellidos, Alumno.nombre).all()
        if current_user.rol == "tic":
            alumnos_archivados = Alumno.query.filter_by(
                grupo_id=grupo_id,
                activo=False
            ).order_by(Alumno.apellidos, Alumno.nombre).all()

    return render_template(
        "alumnos/alumnos_por_grupo.html",
        grupos=grupos,
        grupo_seleccionado=grupo_seleccionado,
        alumnos=alumnos,
        alumnos_archivados=alumnos_archivados
    )

@main_bp.route("/alumno/<int:alumno_id>/activar", methods=["POST"])
@login_required
def activar_alumno(alumno_id):
    from .models import Alumno, db
    if current_user.rol != "tic":
        abort(403)

    alumno = Alumno.query.get_or_404(alumno_id)
    grupo_id = alumno.grupo_id
    alumno.activo = True
    alumno.fecha_baja = None
    db.session.commit()
    return redirect(url_for("main.listar_alumnos", grupo_id=grupo_id))

@main_bp.route("/alumno/<int:alumno_id>")
@login_required
def ver_alumno(alumno_id):
    from .models import Alumno, AlumnoResponsable

    alumno = Alumno.query.get_or_404(alumno_id)

    # Obtener responsable principal
    asoc_principal = AlumnoResponsable.query.filter_by(alumno_id=alumno_id, principal=True).first()
    id_responsable_principal = asoc_principal.responsable_id if asoc_principal else None

    return render_template(
        "alumnos/ver_alumno.html",
        alumno=alumno,
        id_responsable_principal=id_responsable_principal
    )

@main_bp.route("/alumno/<int:alumno_id>/eliminar", methods=["POST"])
@login_required
def eliminar_alumno(alumno_id):
    alumno = Alumno.query.get_or_404(alumno_id)
    grupo_id = alumno.grupo_id
    alumno.activo = False
    alumno.fecha_baja = date.today()
    db.session.commit()

    return redirect(url_for("main.listar_alumnos", grupo_id=grupo_id))

@main_bp.route('/grupo/<int:grupo_id>/nuevo_alumno', methods=['GET', 'POST'])
@login_required
def nuevo_alumno(grupo_id):
    grupo = Grupo.query.get_or_404(grupo_id)

    if request.method == 'POST':
        # Crear nuevo alumno con todos los campos
        nuevo_alumno = Alumno(
            nombre=request.form['nombre'],
            apellidos=request.form['apellidos'],
            identificacion=request.form['identificacion'],
            direccion=request.form.get('direccion'),
            telefono=request.form.get('telefono'),
            email=request.form.get('email'),
            observaciones=request.form.get('observaciones'),
            grupo_id=grupo.id
        )

        db.session.add(nuevo_alumno)
        db.session.flush()  # Obtener ID del alumno antes de commit

        # ----------------------------
        # Asociar responsables existentes (select2)
        # ----------------------------
        responsable_ids = request.form.getlist('responsable_ids')
        for rid in responsable_ids:
            responsable = Responsable.query.get(int(rid))
            if responsable:
                nuevo_alumno.responsables.append(responsable)
                # Marcar como principal si corresponde
                if request.form.get('principal_id') == str(rid):
                    responsable.principal = True

        # ----------------------------
        # Añadir nuevos responsables
        # ----------------------------
        form_data = request.form
        for key in form_data:
            if key.startswith("nuevo_responsables[") and key.endswith("][nombre]"):
                index = key.split("[")[1].split("]")[0]
                nombre = form_data.get(f"nuevo_responsables[{index}][nombre]", "").strip()
                telefono = form_data.get(f"nuevo_responsables[{index}][telefono]", "").strip()

                if nombre:
                    responsable = Responsable(nombre=nombre, telefono=telefono)
                    db.session.add(responsable)
                    db.session.flush()  # Obtener ID

                    nuevo_alumno.responsables.append(responsable)

                    # Ver si es el responsable principal
                    if form_data.get('principal_id') == f"nuevo_{index}":
                        responsable.principal = True

        db.session.commit()
        flash('Alumno registrado correctamente.', 'success')
        return redirect(url_for('main.listar_alumnos', grupo_id=grupo.id))

    return render_template('alumnos/nuevo_alumno.html', grupo=grupo)

@main_bp.route('/buscar_responsables')
@login_required
def buscar_responsables():
    termino = request.args.get('q', '').strip()

    if not termino:
        return jsonify([])

    resultados = Responsable.query.filter(
        (Responsable.nombre.ilike(f"%{termino}%")) |
        (Responsable.telefono.ilike(f"%{termino}%"))
    ).limit(10).all()

    data = [
        {
            'id': responsable.id,
            'text': f"{responsable.nombre} ({responsable.telefono})"
        }
        for responsable in resultados
    ]

    return jsonify(data)

@main_bp.route('/alumnos/<int:alumno_id>/editar', methods=['GET', 'POST'])
@login_required
def editar_alumno(alumno_id):
    alumno = Alumno.query.get_or_404(alumno_id)
    grupo = alumno.grupo
    todos_los_responsables = Responsable.query.all()

    asociaciones_actuales = alumno.alumno_responsable_asociaciones
    id_responsable_principal = None
    for asoc in asociaciones_actuales:
        if asoc.principal:
            id_responsable_principal = asoc.responsable_id
            break

    if request.method == 'POST':
        # 1. Actualizar datos del alumno
        alumno.nombre = request.form['nombre']
        alumno.apellidos = request.form['apellidos']
        alumno.identificacion = request.form.get('identificacion')
        alumno.direccion = request.form.get('direccion')
        alumno.telefono = request.form.get('telefono')
        alumno.email = request.form.get('email')
        alumno.observaciones = request.form.get('observaciones')
        alumno.grupo_id = request.form.get('grupo_id')

        # 2. Responsable principal seleccionado
        id_nuevo_principal = request.form.get('principal')  # puede ser un ID o "nuevo"

        # 3. Eliminar responsables seleccionados
        ids_eliminados = request.form.getlist('eliminar_responsables')

        for asoc in asociaciones_actuales:
            responsable = asoc.responsable
            rid = str(responsable.id)

            if rid in ids_eliminados:
                db.session.delete(asoc)
                continue

            # Actualizar nombre y teléfono del responsable
            responsable.nombre = request.form.get(f'nombre_responsable_{rid}', responsable.nombre)
            responsable.telefono = request.form.get(f'telefono_responsable_{rid}', responsable.telefono)

            # Marcar si es principal
            asoc.principal = (rid == id_nuevo_principal)

        # 4. Añadir responsable existente desde el desplegable
        nuevo_id = request.form.get("nuevo_responsable_id")
        if nuevo_id:
            nuevo_rid = int(nuevo_id)
            if nuevo_rid not in [asoc.responsable_id for asoc in asociaciones_actuales]:
                responsable = Responsable.query.get(nuevo_rid)
                if responsable:
                    nueva_asoc = AlumnoResponsable(
                        alumno_id=alumno.id,
                        responsable_id=nuevo_rid,
                        principal=(nuevo_id == id_nuevo_principal)
                    )
                    db.session.add(nueva_asoc)

        # 5. Crear nuevo responsable si se ha rellenado el formulario
        nuevo_nombre = request.form.get("nuevo_nombre")
        nuevo_telefono = request.form.get("nuevo_telefono")
        if nuevo_nombre and nuevo_telefono:
            nuevo_responsable = Responsable(nombre=nuevo_nombre, telefono=nuevo_telefono)
            db.session.add(nuevo_responsable)
            db.session.flush()  # Para obtener su ID antes del commit

            nueva_asoc = AlumnoResponsable(
                alumno_id=alumno.id,
                responsable_id=nuevo_responsable.id,
                principal=(id_nuevo_principal == "nuevo")
            )
            db.session.add(nueva_asoc)

        db.session.commit()
        flash("Alumno actualizado correctamente", "success")
        return redirect(url_for('main.listar_alumnos', grupo_id=alumno.grupo_id))

    # Para el formulario GET
    responsables_actuales = [
        {
            "asoc": asoc,
            "responsable": asoc.responsable
        } for asoc in asociaciones_actuales
    ]

    responsables_ids = [asoc.responsable_id for asoc in asociaciones_actuales]
    responsables_no_asociados = [r for r in todos_los_responsables if r.id not in responsables_ids]

    return render_template(
        'alumnos/editar_alumno.html',
        alumno=alumno,
        grupo=grupo,
        grupos=Grupo.query.all(),
        responsables_actuales=responsables_actuales,
        id_responsable_principal=id_responsable_principal,
        responsables_no_asociados=responsables_no_asociados
    )

# ╔════════════════════════════════════════════════════════════════════════╗
# ║                            RUTAS DE GRUPOS                             ║
# ╚════════════════════════════════════════════════════════════════════════╝

@main_bp.route("/grupos")
@login_required
@rol_requerido("tic")
def listar_grupos():
    from .models import Grupo
    grupos = Grupo.query.order_by(Grupo.orden).all()
    return render_template("grupos/listar_grupos.html", grupos=grupos)

@main_bp.route("/grupo/<int:grupo_id>/editar", methods=["GET", "POST"])
@login_required
@rol_requerido("tic")
def editar_grupo(grupo_id):
    from .models import Grupo, Usuario, db

    grupo = Grupo.query.get_or_404(grupo_id)

    # Todos los docentes disponibles para seleccionar como profesores del grupo
    profesores = Usuario.query.all()
    tutores_posibles = profesores  # Por si quieres usarlos en la plantilla

    if request.method == "POST":
        grupo.nombre = request.form["nombre"]
        grupo.periodo = request.form["periodo"]
        grupo.orden = request.form.get("orden") or None

        # ---------- Tutor ----------
        tutor_id = request.form.get("tutor_id")
        if tutor_id:
            tutor = Usuario.query.get(int(tutor_id))
            if tutor and tutor.rol != "tutor":
                tutor.rol = "tutor"  # cambia el rol automáticamente si no lo tiene
            grupo.tutor = tutor
        else:
            grupo.tutor = None

        # ---------- Profesores asignados ----------
        ids_profesores = request.form.getlist("profesores_ids")
        grupo.profesores = Usuario.query.filter(Usuario.id.in_(ids_profesores)).all()

        db.session.commit()
        flash("Grupo actualizado correctamente.", "success")
        return redirect(url_for("main.listar_grupos"))

    return render_template(
        "grupos/editar_grupo.html",
        grupo=grupo,
        profesores=profesores,
        tutores_posibles=tutores_posibles
    )

    tutores_posibles = Usuario.query.filter_by(archivado=False).all()
    return render_template("grupos/editar_grupo.html", grupo=grupo, tutores_posibles=tutores_posibles, profesores=profesores)

@main_bp.route('/grupo/<int:grupo_id>/alumnos')
@login_required
def obtener_alumnos(grupo_id):
    alumnos = Alumno.query.filter_by(grupo_id=grupo_id, activo=True).order_by(Alumno.apellidos).all()
    alumnos_json = [{'id': a.id, 'nombre': a.nombre + " " + a.apellidos} for a in alumnos]
    return jsonify(alumnos_json)

# ╔════════════════════════════════════════════════════════════════════════╗
# ║                        RUTAS DE AMONESTACIONES                         ║
# ╚════════════════════════════════════════════════════════════════════════╝

@main_bp.route("/amonestaciones", methods=["GET", "POST"])
@login_required
def crear_amonestacion():
    if request.method == "POST":
        alumno_id = request.form.get("alumno_id")
        motivo = request.form.get("motivo")
        descripcion = request.form.get("descripcion")

        amonestacion = Amonestacion(
            alumno_id=alumno_id,
            profesor_id=current_user.id,
            motivo=motivo,
            descripcion=descripcion
        )
        db.session.add(amonestacion)
        db.session.commit()

        alumno = Alumno.query.get(alumno_id)
        grupo = Grupo.query.get(alumno.grupo_id)
        tutor = Usuario.query.get(grupo.tutor_id)

        if tutor and tutor.telefono:
            mensaje = (
                f"📢 Jefatura de estudios: "
                f"Se ha registrado una nueva amonestación para {alumno.nombre}, del grupo {grupo.nombre}. "
                f"Motivo: {motivo}. Por favor, revisa la plataforma."
            )

            # Fecha y hora en Madrid
            tz_madrid = pytz.timezone("Europe/Madrid")
            fecha_madrid = datetime.now(tz_madrid)

            #ok, respuesta = enviar_amonestacion_whatsapp(telefono=tutor.telefono,amonestacion=amonestacion, fecha_madrid=fecha_madrid)
            #COMENTADO ESPERANDO A QUE EL NOMBRE SE REGISTRE
            #ok, respuesta = enviar_sms_amonestacion_utils(telefono=tutor.telefono,amonestacion=amonestacion)
            #if not ok:
            #    flash("Error al enviar SMS al tutor.", "danger")

        return redirect(url_for("main.crear_amonestacion"))

    # GET
    grupos = Grupo.query.order_by(Grupo.orden).all()
    page = request.args.get("page", 1, type=int)

    # Por defecto, solo mostramos amonestaciones activas
    amonestaciones_query = Amonestacion.query.filter_by(archivada=False)
    if current_user.rol in ["jefatura", "tic"]:
        pass
    elif current_user.rol == "tutor":
        grupo_tutoria = Grupo.query.filter_by(tutor_id=current_user.id).first()
        if grupo_tutoria:
            amonestaciones_query = Amonestacion.query.filter(
                (Amonestacion.profesor_id == current_user.id) |
                (Amonestacion.alumno.has(grupo_id=grupo_tutoria.id))
            )
        else:
            amonestaciones_query = Amonestacion.query.filter_by(profesor_id=current_user.id)
    else:
        amonestaciones_query = Amonestacion.query.filter_by(profesor_id=current_user.id)
    # Aplicar orden y paginación
    amonestaciones = amonestaciones_query.order_by(Amonestacion.fecha.desc()).all()

    return render_template("amonestaciones.html", grupos=grupos, amonestaciones=amonestaciones, es_tutor=current_user.rol == "tutor", grupo_tutoria=grupo_tutoria if current_user.rol == "tutor" else None)

@main_bp.route("/enviar_amonestacion", methods=["POST"])
@login_required
def enviar_amonestacion():
    amonestacion_id = request.form.get("id")
    responsable_id = request.form.get("responsable_id")

    amonestacion = Amonestacion.query.get_or_404(amonestacion_id)
    responsable = Responsable.query.get_or_404(responsable_id)

    if amonestacion.estado != "aceptada":
        flash("La amonestación debe estar aceptada antes de enviarla", "warning")
        return redirect(url_for("main.crear_amonestacion"))

    mensaje = f"Amonestación para {amonestacion.alumno.nombre} {amonestacion.alumno.apellidos}:\n"
    mensaje += f"Motivo: {amonestacion.motivo}\n"
    mensaje += f"Descripción: {amonestacion.descripcion}\n"
    hora_madrid = amonestacion.fecha.astimezone(ZoneInfo("Europe/Madrid"))
    mensaje += f"Fecha: {hora_madrid.strftime('%d/%m/%Y %H:%M')}"

    # Mostrar la URL de WhatsApp en consola (puedes integrarla en HTML si quieres)
    from urllib.parse import quote
    mensaje_whatsapp = quote(mensaje)
    url = f"https://wa.me/{responsable.telefono}?text={mensaje_whatsapp}"
    print(f"[DEBUG] WhatsApp URL: {url}")

    flash(f"Amonestación preparada para envío a {responsable.nombre}.", "success")
    return redirect(url_for("main.crear_amonestacion"))

@main_bp.route("/revisar_amonestacion", methods=["POST"])
@login_required
def revisar_amonestacion():
    if not current_user.es_jefatura:
        return jsonify({"ok": False, "error": "Acceso denegado"}), 403

    id = request.form.get("id")
    accion = request.form.get("accion")

    amonestacion = Amonestacion.query.get_or_404(id)

    if accion == "aceptar":
        amonestacion.estado = "aceptada"
    elif accion == "rechazar":
        amonestacion.estado = "rechazada"
    else:
        return jsonify({"ok": False, "error": "Acción inválida"}), 400

    db.session.commit()

    return jsonify({
        "ok": True,
        "estado": amonestacion.estado,
        "id": amonestacion.id
    })

@main_bp.route("/revisar_amonestacion_ajax", methods=["POST"])
@login_required
def revisar_amonestacion_ajax():
    amonestacion_id = request.form.get("id")
    accion = request.form.get("accion")

    amonestacion = Amonestacion.query.get(amonestacion_id)

    if not amonestacion or current_user.rol not in ["jefatura", "tic"]:
        return jsonify({"success": False, "mensaje": "No autorizado"}), 403

    if accion == "aceptar":
        amonestacion.estado = "aceptada"
    elif accion == "rechazar":
        amonestacion.estado = "rechazada"
    else:
        return jsonify({"success": False, "mensaje": "Acción no válida"}), 400

    db.session.commit()

    html_notificacion = ""
    if accion == "aceptar" and amonestacion.alumno.responsables:
        html_notificacion = render_template(
            "partials/notificacion_responsables.html",
            amonestacion=amonestacion,
            mostrar_collapse=True  # <-- ¡clave!
        )
        html_notificacion = f"""
        <div class="mt-3">
          <div class="alert alert-success text-end py-1 px-3 w-100" style="font-size: 0.9rem;">
            <i class="bi bi-check-circle-fill"></i> Ya puedes notificar a los responsables
          </div>
          {html_notificacion}
        </div>
        """

    return jsonify({
        "success": True,
        "nuevo_estado": amonestacion.estado,
        "html_notificacion": html_notificacion
    })

@main_bp.route("/enviar_sms/<int:amonestacion_id>", methods=["POST"])
@login_required
def enviar_sms_amonestacion(amonestacion_id):
    responsable_id = request.form.get("responsable_id")

    amon = Amonestacion.query.get_or_404(amonestacion_id)
    responsable = Responsable.query.get_or_404(responsable_id)

    telefono = responsable.telefono
    print("su responsable es:", responsable.nombre)
    print("el teléfono de su responsable es:", telefono)

    ok, respuesta = enviar_sms_amonestacion_utils(telefono, amon)

    if ok:
        amon.enviado_responsables = True
        amon.fecha_envio_sms = datetime.now(ZoneInfo("Europe/Madrid"))
        db.session.commit()
        return jsonify({
            "success": True,
            "mensaje": "SMS enviado correctamente",
            "fecha_envio": amon.fecha_envio_sms.strftime('%d-%m-%Y %H:%M')
        })
    else:
        return jsonify({
            "success": False,
            "mensaje": f"Error al enviar SMS: {respuesta}"
        }), 400

@main_bp.route("/amonestaciones/<int:amonestacion_id>/pdf")
@login_required
def descargar_amonestacion_pdf(amonestacion_id):
    amonestacion = Amonestacion.query.get_or_404(amonestacion_id)

    # Creamos el buffer PDF en memoria
    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4, rightMargin=2 * cm, leftMargin=2 * cm, topMargin=2 * cm,
                            bottomMargin=2 * cm)

    styles = getSampleStyleSheet()
    styles.add(ParagraphStyle(name="CustomTitle", fontSize=16, leading=20, spaceAfter=20, alignment=TA_LEFT))
    styles.add(ParagraphStyle(name="Heading", fontSize=12, spaceBefore=12, spaceAfter=6, alignment=TA_LEFT))
    styles.add(ParagraphStyle(name="Body", fontSize=11, spaceAfter=10))

    elements = []

    # Logo del centro (ajusta la ruta si usas otra)
    ruta_logo = os.path.join(current_app.root_path, 'static', 'img', 'logo.JPG')
    try:
        logo = Image(ruta_logo, width=3 * cm, height=3 * cm)
    except:
        logo = None

    title = Paragraph("<b>AMONESTACIÓN DISCIPLINARIA</b>", styles["CustomTitle"])

    # Tabla de 2 columnas: logo (izquierda), título (centrado)
    header_table = Table(
        [[logo, title]],
        colWidths=[4 * cm, 12 * cm]
    )

    header_table.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('ALIGN', (1, 0), (1, 0), 'CENTER'),
        ('LEFTPADDING', (0, 0), (-1, -1), 0),
        ('RIGHTPADDING', (0, 0), (-1, -1), 0),
        ('BOTTOMPADDING', (0, 0), (-1, -1), 12),
    ]))

    elements.append(header_table)
    elements.append(Spacer(1, 20))

    # Datos principales
    alumno = f"{amonestacion.alumno.nombre} {amonestacion.alumno.apellidos}" if amonestacion.alumno else "Sin alumno"
    profesor = amonestacion.profesor.nombre if amonestacion.profesor else "Sin profesor"
    fecha = amonestacion.fecha.strftime("%d/%m/%Y %H:%M")

    elements.append(Paragraph(f"<b>Alumno:</b> {alumno}", styles["Body"]))
    elements.append(Paragraph(f"<b>Fecha y hora:</b> {fecha}", styles["Body"]))
    elements.append(Paragraph(f"<b>Profesor:</b> {profesor}", styles["Body"]))

    # Motivo y descripción
    elements.append(Spacer(1, 12))
    elements.append(Paragraph("<b>Motivo:</b>", styles["Heading"]))
    elements.append(Paragraph(amonestacion.motivo or "Sin motivo", styles["Body"]))

    elements.append(Spacer(1, 12))
    elements.append(Paragraph("<b>Descripción:</b>", styles["Heading"]))
    elements.append(Paragraph(amonestacion.descripcion or "Sin descripción", styles["Body"]))

    # Línea divisoria
    elements.append(Spacer(1, 30))
    elements.append(HRFlowable(width="100%", thickness=1, color="#000000"))
    elements.append(Spacer(1, 12))

    # Campos para firma del tutor legal
    fields_style = styles["Body"]
    fields_style.leading = 16

    elements.append(Paragraph("<b>Padre/Madre/Tutor/a:</b>", fields_style))
    elements.append(Spacer(1, 20))
    elements.append(Paragraph("<b>Nombre:</b>", fields_style))
    elements.append(Spacer(1, 20))
    elements.append(Paragraph("<b>DNI:</b>", fields_style))
    elements.append(Spacer(1, 20))
    elements.append(Paragraph("<b>Teléfono:</b>", fields_style))
    elements.append(Spacer(1, 30))

    # Función para añadir metadatos al PDF
    def set_pdf_metadata(canvas, doc):
        canvas.setAuthor("Colegio Severo Ochoa")
        canvas.setTitle("Amonestación disciplinaria - " + alumno)
        canvas.setSubject("Amonestación a estudiante")
        canvas.setKeywords("amonestación, disciplina, alumno")

    # Generar PDF
    doc.build(elements, onFirstPage=set_pdf_metadata)
    buffer.seek(0)

    filename = f"amonestacion_{alumno.replace(' ', '_')}.pdf"
    return send_file(buffer, as_attachment=True, download_name=filename, mimetype='application/pdf')

@main_bp.route("/expulsiones/nueva", methods=["POST"])
@login_required
def crear_expulsion():

    alumno_id = request.form.get("alumno_id")
    articulo = request.form.get("articulo")
    apartado = request.form.get("apartado")
    dias_expulsion = int(request.form.get("dias_expulsion"))
    fecha_inicio = request.form.get("fecha_inicio")
    fecha_fin = request.form.get("fecha_fin")

    nueva_expulsion = Expulsion(
        alumno_id=alumno_id,
        articulo=articulo,
        apartado=apartado,
        dias_expulsion=dias_expulsion,
        fecha_inicio=fecha_inicio,
        fecha_fin=fecha_fin
    )
    db.session.add(nueva_expulsion)
    db.session.commit()

    flash("Expulsión registrada correctamente.", "success")
    return redirect(url_for("main.ver_expulsiones"))

@main_bp.route("/expulsiones")
@login_required
@rol_requerido("tic", "jefatura")
def ver_expulsiones():
    grupos = Grupo.query.order_by(Grupo.orden).all()
    expulsiones = (
        Expulsion.query
        .join(Alumno)
        .join(Grupo)
        .filter(Expulsion.archivada == False)
        .order_by(Expulsion.fecha_creacion.desc())
        .all()
    )

    return render_template(
        "expulsiones.html",
        expulsiones=expulsiones,
        grupos=grupos
    )

@main_bp.route("/expulsiones/historico")
@login_required
@rol_requerido("tic", "jefatura")
def historico_expulsiones():
    expulsiones = (
        Expulsion.query
        .join(Alumno)
        .join(Grupo)
        .filter(Expulsion.archivada == True)
        .order_by(Expulsion.fecha_creacion.desc())
        .all()
    )

    grupos = Grupo.query.order_by(Grupo.orden).all()
    return render_template(
        "expulsiones_historico.html",
        expulsiones=expulsiones,
        grupos=grupos
    )

@main_bp.route("/amonestaciones/historico")
@login_required
@rol_requerido("tic", "jefatura")
def historico_amonestaciones():
    amonestaciones = (
        Amonestacion.query
        .filter_by(archivada=True)
        .order_by(Amonestacion.fecha.desc())
        .all()
    )
    grupos = Grupo.query.order_by(Grupo.orden).all()
    return render_template(
        "amonestaciones_historico.html",
        amonestaciones=amonestaciones,
        grupos=grupos
    )

# Asegura que la fecha salga en español
#try:
#    locale.setlocale(locale.LC_TIME, 'es_ES.UTF-8')
#except:
#    locale.setlocale(locale.LC_TIME, 'es_ES')

from docxtpl import DocxTemplate
from babel.dates import format_date
@main_bp.route('/expulsion/<int:expulsion_id>/descargar')
@login_required
def descargar_expulsion_docx(expulsion_id):
    expulsion = Expulsion.query.get_or_404(expulsion_id)
    alumno = expulsion.alumno
    grupo = alumno.grupo

    # Formatear fechas
    fecha_inicio = format_date(expulsion.fecha_inicio, locale='es_ES', format='d \'de\' MMMM')
    fecha_fin = format_date(expulsion.fecha_fin, locale='es_ES', format='d \'de\' MMMM')
    fecha_actual = format_date(datetime.now(), locale='es_ES', format="d 'de' MMMM 'de' y")

    # Ruta a la plantilla
    template_path = current_app.root_path + "/static/docs/plantilla_expulsion.docx"

    # Cargar plantilla
    doc = DocxTemplate(template_path)

    # Contexto con los campos que has definido
    context = {
        "articulo": expulsion.articulo.strip() if expulsion.articulo else "",
        "apartado": expulsion.apartado.strip() if expulsion.apartado else "",
        "nombre_alumno": alumno.nombre.title(),
        "apellidos_alumno": alumno.apellidos.title(),
        "grupo": grupo.nombre if grupo else "Grupo no asignado",
        "dias_expulsion": expulsion.dias_expulsion,
        "fecha_inicio": fecha_inicio,
        "fecha_fin": fecha_fin,
        "fecha_actual": fecha_actual
    }

    # Rellenar plantilla
    doc.render(context)

    # Guardar en memoria
    output = BytesIO()
    doc.save(output)
    output.seek(0)

    # Descargar como archivo Word
    filename = f"expulsion_{alumno.nombre}_{alumno.apellidos}.docx"
    return send_file(output, as_attachment=True, download_name=filename, mimetype='application/vnd.openxmlformats-officedocument.wordprocessingml.document')

# ╔════════════════════════════════════════════════════════════════════════╗
# ║                            RUTAS DE RESERVAS                           ║
# ╚════════════════════════════════════════════════════════════════════════╝

@main_bp.route("/reservas/sala-reuniones")
@login_required
def ver_calendario_sala_reuniones():
    return render_calendario_espacio(
        nombre_espacio= "sala_reuniones",
        plantilla="reservas/sala_reuniones.html",
        nombre_visible="Sala de reuniones")

@main_bp.route("/reservas/aula-taller")
@login_required
def ver_calendario_aula_taller():
    franjas_bloqueadas = {
        'Monday': [
            {"franja": "10:20-11:15", "asignatura": "FyQ 3º ESO"},
            {"franja": "11:45-12:40", "asignatura": "FyQ 4º ESO"},
            {"franja": "12:40-13:35", "asignatura": "ByG 4º ESO"},
            {"franja": "13:35-14:30", "asignatura": "Taller de Matemáticas"}
        ],
        'Tuesday': [
            {"franja": "10:20-11:15", "asignatura": "Tecnología 2º ESO"},
            {"franja": "11:45-12:40", "asignatura": "FyQ 4º ESO"}
        ],
        'Wednesday': [
            {"franja": "09:25-10:20", "asignatura": "FyQ 2º ESO"},
            {"franja": "11:45-12:40", "asignatura": "FyQ 4º ESO"},
            {"franja": "12:40-13:35", "asignatura": "Biología 1º ESO"}
        ],
        'Thursday': [
            {"franja": "08:30-09:25", "asignatura": "Tecnología 3º ESO"},
            {"franja": "12:40-13:35", "asignatura": "Taller Mates"},
        ],
        'Friday': [
            {"franja": "11:45-12:40", "asignatura": "Biología 3º ESO"}
        ]
    }
    return render_calendario_espacio(
        franjas_bloqueadas=franjas_bloqueadas,
        nombre_espacio="aula_taller",
        plantilla="reservas/aula_taller.html",
        nombre_visible="Aula Taller"
    )

@main_bp.route("/reservas/departamento-taquillas")
@login_required
def ver_calendario_departamento_taquillas():
    return render_calendario_espacio(
        nombre_espacio="departamento_taquillas",
        plantilla="reservas/reuniones_taquillas.html",
        nombre_visible="Departamento Taquillas"
    )

@main_bp.route("/reservas/laboratorio")
@login_required
def ver_calendario_laboratorio():
    return render_calendario_espacio(
        nombre_espacio="laboratorio",
        plantilla="reservas/laboratorio.html",
        nombre_visible="Laboratorio"
    )

@main_bp.route("/reservas/aula-digital")
@login_required
def ver_calendario_aula_digital():
    franjas_bloqueadas = {
        "Monday": [],

        "Tuesday": [
            {"franja": "11:45-12:40", "asignatura": "Economía"},
            {"franja": "12:40-13:35", "asignatura": "MRD"}
        ],

        "Wednesday": [
            {"franja": "08:30-09:25", "asignatura": "MRD"},
            {"franja": "10:20-11:15", "asignatura": "Proyecto 2ºCFGB"},
            {"franja": "12:40-13:35", "asignatura": "Digitalización"}
        ],

        "Thursday": [
            {"franja": "10:20-11:15", "asignatura": "Digitalización"}
        ],

        "Friday": [
            {"franja": "11:45-12:40", "asignatura": "Digitalización"},
            {"franja": "13:35-14:30", "asignatura": "Proyecto 2ºCFGB"}
        ]
    }
    return render_calendario_espacio(
        franjas_bloqueadas = franjas_bloqueadas,
        nombre_espacio="aula_digital",
        plantilla="reservas/aula_digital.html",
        nombre_visible="Aula Digital"
    )

@main_bp.route("/reservas/biblioteca")
@login_required
def ver_calendario_biblioteca():
    return render_calendario_espacio_primaria(
        nombre_espacio="biblioteca",
        plantilla="reservas/biblioteca.html",
        nombre_visible="Biblioteca"
    )

@main_bp.route("/reservas/<espacio>/reservar", methods=["POST"])
@login_required
def reservar_espacio(espacio):
    fecha = request.form.get("fecha")
    franja = request.form.get("franja")

    ya_reservada = ReservaSala.query.filter_by(
        fecha=fecha,
        franja_horaria=franja,
        espacio=espacio
    ).first()

    if ya_reservada:
        flash("Esta franja ya está reservada.", "danger")
    else:
        reserva = ReservaSala(
            usuario_id=current_user.id,
            fecha=fecha,
            franja_horaria=franja,
            espacio=espacio
        )
        db.session.add(reserva)
        db.session.commit()
        flash("Reserva realizada con éxito.", "success")

        enviar_correo_reserva_espacio(reserva, espacio, current_user)

    return redirect(url_for(f"main.ver_calendario_{espacio}"))

@main_bp.route("/reservas/<espacio>/cancelar", methods=["POST"])
@login_required
def cancelar_reserva_espacio(espacio):
    reserva_id = request.form.get("reserva_id")
    reserva = ReservaSala.query.get_or_404(reserva_id)

    if reserva.usuario_id != current_user.id:
        flash("No tienes permiso para cancelar esta reserva.", "danger")
    else:
        db.session.delete(reserva)
        db.session.commit()
        flash("Reserva cancelada correctamente.", "success")

    return redirect(url_for(f"main.ver_calendario_{espacio}"))

@main_bp.route("/reservar-material", methods=["GET", "POST"])
@login_required
def reservas_material():
    return "Esta ruta está desactivada temporalmente.", 403
    if request.method == "POST":
        reserva = ReservaInformatica(
            usuario_id=current_user.id,
            fecha=request.form["fecha"],
            franja=request.form["franja"],
            grupo_id=request.form["grupo_id"],
            cantidad=request.form["cantidad"],
            observaciones=request.form["observaciones"]
        )
        db.session.add(reserva)
        db.session.commit()
        flash("Reserva realizada correctamente", "success")
        return redirect(url_for("main.reservas_material"))

    # GET
    hoy = date.today()
    dias_semana_actual = [hoy + timedelta(days=i) for i in range(7) if (hoy + timedelta(days=i)).weekday() < 5]
    dias_semana_siguiente = [hoy + timedelta(days=i + 7) for i in range(7) if
                             (hoy + timedelta(days=i + 7)).weekday() < 5]
    franjas_horarias = [
        "08:30-09:25",
        "09:25-10:20",
        "10:20-11:15",
        "11:45-12:40",
        "12:40-13:35",
        "13:35-14:30",
    ]
    reservas = ReservaInformatica.query.filter(ReservaInformatica.estado != "CANCELADA").all()
    reservas_dict = defaultdict(list)
    for r in reservas:
        reservas_dict[(r.fecha, r.franja_horaria)].append(r)

    usuarios = {u.id: u.nombre for u in Usuario.query.all()}
    grupos = Grupo.query.order_by(Grupo.orden).all()

    # Paginación de reservas del usuario actual
    page = request.args.get('page', 1, type=int)
    if current_user.rol == "tic":
        # Mostrar todas las reservas si eres TIC
        reservas_usuario = ReservaInformatica.query.order_by(ReservaInformatica.fecha.desc(), ReservaInformatica.franja_horaria.desc()).paginate(page=page, per_page=10)
    else:
        # Solo mostrar las del propio usuario
        reservas_usuario = ReservaInformatica.query.filter_by(usuario_id=current_user.id).order_by(ReservaInformatica.fecha.desc(), ReservaInformatica.franja_horaria.desc()).paginate(page=page, per_page=10)

    # DEBUG: mostrar tipo de cada valor en el diccionario 'reservas'
    for clave, valor in reservas_dict.items():
        print(f"Clave: {clave}, Tipo de valor: {type(valor)}")

    return render_template("reserva_material/calendario.html",
                           dias_semana_actual=dias_semana_actual,
                           dias_semana_siguiente=dias_semana_siguiente,
                           franjas_horarias=franjas_horarias,
                           reservas=reservas_dict,
                           usuarios=usuarios,
                           grupos=grupos,
                           reservas_usuario=reservas_usuario,
                           current_date=date.today(),
                           dias_es={"Monday": "Lunes", "Tuesday": "Martes", "Wednesday": "Miércoles",
                                    "Thursday": "Jueves", "Friday": "Viernes", "Saturday": "Sábado",
                                    "Sunday": "Domingo"})

@main_bp.route('/reserva-material', methods=['GET', 'POST'])
@login_required
def formulario_reserva_material():
    fecha = request.args.get('fecha')
    franja = request.args.get('franja')

    grupos = Grupo.query.order_by(Grupo.orden).all()  # Ordenado por orden

    if request.method == 'POST':
        nueva_reserva = ReservaInformatica(
            usuario_id=current_user.id,
            grupo_id=request.form['grupo_id'],
            tipo_equipo=request.form.get('tipo_equipo', 'portátil'),  # ← opcional con valor por defecto
            cantidad=request.form['cantidad'],
            observaciones=request.form.get('observaciones'),
            fecha=request.form['fecha'],
            franja_horaria=request.form['franja'],
            estado='PENDIENTE'
        )
        db.session.add(nueva_reserva)
        db.session.commit()

        # Enviar email
        try:
            msg = Message(
                subject="Nueva solicitud de reserva",
                sender=("Panel de Docentes", current_app.config["MAIL_USERNAME"]),
                recipients=["mjesusrodriguez@severoochoa.es"],  # <-- Cámbialo por el tuyo
                html=f"""
                <h2 style="color:#2c3e50;">Nueva reserva de material realizada</h2>
                <p><strong>📅 Fecha:</strong> {nueva_reserva.fecha}</p>
                <p><strong>🕒 Franja horaria:</strong> {nueva_reserva.franja_horaria}</p>
                <p><strong>👩‍🏫 Profesor:</strong> {current_user.nombre}</p>
                <p><strong>👨‍👩‍👧 Grupo:</strong> {nueva_reserva.grupo.nombre}</p>
                <p><strong>💻 Tipo de equipo:</strong> {nueva_reserva.tipo_equipo.capitalize()}</p>
                <p><strong>🔢 Cantidad:</strong> {nueva_reserva.cantidad}</p>
                <p><strong>📝 Observaciones:</strong> {nueva_reserva.observaciones or "Ninguna"}</p>
                <p><strong>📌 Estado:</strong> <span style="color:orange;"><strong>{nueva_reserva.estado}</strong></span></p>
                <hr>
                <p style="font-size:0.9em; color:#888;">Este mensaje ha sido generado automáticamente por el sistema de reservas del centro.</p>
                """
            )
            mail.send(msg)
        except Exception as e:
            print("ERROR EN ENVÍO DE EMAIL:", e)
            flash("Reserva realizada, pero no se pudo enviar el correo: " + str(e), "warning")
        else:
            flash("Reserva realizada correctamente y correo enviado.", "success")

        return redirect(url_for('main.reservas_material'))

    return render_template('reserva_material/formulario_reserva.html',
                           fecha=fecha,
                           franja=franja,
                           grupos=grupos)

@main_bp.route("/cancelar-reserva-material", methods=["POST"])
@login_required
def cancelar_reserva_material():
    reserva_id = request.form.get("reserva_id")

    reserva = ReservaInformatica.query.get(reserva_id)
    if not reserva:
        flash("Reserva no encontrada", "danger")
        return redirect(url_for("main.reservas_material"))

    if reserva.usuario_id != current_user.id:
        flash("No tienes permiso para cancelar esta reserva", "danger")
        return redirect(url_for("main.reservas_material"))

    reserva.estado = "CANCELADA"
    db.session.commit()
    flash("Reserva cancelada correctamente", "success")
    return redirect(url_for("main.reservas_material"))

@main_bp.route("/descargar-reserva/<int:reserva_id>")
@login_required
def descargar_reserva(reserva_id):
    reserva = ReservaInformatica.query.get_or_404(reserva_id)

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4,
                            topMargin=1.5 * cm, bottomMargin=1.5 * cm,
                            leftMargin=2 * cm, rightMargin=2 * cm)

    estilos = getSampleStyleSheet()
    normal = estilos["Normal"]
    normal.fontSize = 11

    titulo = estilos["Title"]
    titulo.fontSize = 16
    titulo.alignment = 1  # Center

    subtitulo = estilos["Normal"]
    subtitulo.fontSize = 12
    subtitulo.alignment = 1  # Center

    negrita = estilos["Heading4"]
    negrita.fontSize = 12

    elementos = []

    # Cabecera con logo a la izquierda y bloque centrado (título + subtítulo) a la derecha
    ruta_logo = os.path.join(current_app.root_path, 'static', 'img', 'logo.JPG')
    logo = Image(ruta_logo, width=3.5 * cm, height=3.5 * cm)

    # Texto del título y subtítulo dentro de una celda
    bloque_texto = [
        Paragraph("<b>PRÉSTAMO DE EQUIPOS INFORMÁTICOS</b>", titulo),
        Paragraph("C.C. Severo Ochoa", subtitulo)
    ]

    cabecera = Table(
        [[logo, bloque_texto]],
        colWidths=[3.5 * cm, 12.5 * cm]
    )
    cabecera.setStyle(TableStyle([
        ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
        ('ALIGN', (1, 0), (1, 0), 'CENTER'),
    ]))
    elementos.append(cabecera)
    elementos.append(Spacer(1, 0.5 * cm))

    # Datos del préstamo
    datos = [
        f"<b>Docente:</b> {reserva.usuario.nombre}",
        f"<b>Fecha:</b> {reserva.fecha.strftime('%d/%m/%Y')}",
        f"<b>Franja horaria:</b> {reserva.franja_horaria}",
        f"<b>Grupo:</b> {reserva.grupo.nombre}"
    ]
    for d in datos:
        elementos.append(Paragraph(d, negrita))

    elementos.append(Spacer(1, 0.5 * cm))

    # Tabla con 25 filas vacías
    encabezado = ["Nº equipo", "Nombre del alumno", "Observaciones"]
    filas = [encabezado] + [["", "", ""] for _ in range(25)]

    tabla = Table(filas, colWidths=[3 * cm, 8 * cm, 5 * cm])
    gris_claro = colors.Color(0.9, 0.9, 0.9)  # RGB entre 0 y 1

    tabla.setStyle(TableStyle([
        ('BACKGROUND', (0, 0), (-1, 0), gris_claro),
        ('TEXTCOLOR', (0, 0), (-1, 0), colors.black),
        ('ALIGN', (0, 0), (-1, -1), 'LEFT'),
        ('FONTNAME', (0, 0), (-1, -1), 'Helvetica-Bold'),
        ('FONTSIZE', (0, 0), (-1, -1), 9),
        ('BOTTOMPADDING', (0, 0), (-1, 0), 6),
        ('GRID', (0, 0), (-1, -1), 0.5, colors.black),
    ]))
    elementos.append(tabla)

    doc.build(elementos)
    buffer.seek(0)
    filename = f"solicitud_prestamo_{reserva.id}.pdf"
    return send_file(buffer, as_attachment=True, download_name=filename, mimetype='application/pdf')

@main_bp.route('/subir-hoja/<int:reserva_id>', methods=['POST'])
@login_required
def subir_hoja(reserva_id):
    reserva = ReservaInformatica.query.get_or_404(reserva_id)
    archivo = request.files['archivo']
    drive_service = build_drive_service()

    if archivo:
        # Guardar temporalmente el archivo
        nombre_archivo = f"{reserva.usuario.nombre}_{reserva.fecha.strftime('%Y-%m-%d')}.pdf"
        filename = secure_filename(nombre_archivo)
        filepath = os.path.join('uploads', filename)
        archivo.save(filepath)

        # Subir a Drive
        archivo_id = subir_archivo_a_drive(
            drive_service,
            filepath,
            reserva.usuario.nombre,
            current_app.config['FOLDER_ID']
        )

        # Guardar el nombre del archivo en la reserva
        reserva.hoja_firmada_nombre = filename
        reserva.hoja_firmada_id = archivo_id
        db.session.commit()

        # Borrar el archivo local si existe
        if os.path.exists(filepath):
            os.remove(filepath)

        flash('Archivo subido correctamente a Google Drive', 'success')
    else:
        flash('No se ha seleccionado ningún archivo', 'danger')

    return redirect(url_for('main.reservas_material'))

# ╔════════════════════════════════════════════════════════════════════════╗
# ║                         RUTAS DE SUSTITUCIONES                         ║
# ╚════════════════════════════════════════════════════════════════════════╝

@main_bp.route("/sustituciones")
@login_required
def ver_sustituciones():
    hoy = date.today()
    zona = timezone("Europe/Madrid")
    ahora = datetime.now().time()

    grupos = Grupo.query.order_by(Grupo.orden).all()
    profesores = Usuario.query.order_by(Usuario.nombre).all()

    if current_user.rol in ["jefatura", "tic"]:
        sustituciones_proximas = Sustitucion.query.filter(
            (Sustitucion.fecha > hoy) |
            ((Sustitucion.fecha == hoy) & (Sustitucion.hora_fin > ahora))
        ).order_by(Sustitucion.fecha.asc(), Sustitucion.hora_inicio.asc()).all()

        sustituciones_pasadas = Sustitucion.query.filter(
            (Sustitucion.fecha < hoy) |
            ((Sustitucion.fecha == hoy) & (Sustitucion.hora_fin <= ahora))
        ).order_by(Sustitucion.fecha.desc(), Sustitucion.hora_inicio.desc()).all()

    else:
        sustituciones_proximas = Sustitucion.query.filter(
            Sustitucion.sustituto_id == current_user.id,
            (Sustitucion.fecha > hoy) |
            ((Sustitucion.fecha == hoy) & (Sustitucion.hora_fin > ahora))
        ).order_by(Sustitucion.fecha.asc(), Sustitucion.hora_inicio.asc()).all()

        ultimas_sustituciones = Sustitucion.query.filter(
            Sustitucion.sustituto_id == current_user.id,
            (Sustitucion.fecha < hoy) |
            ((Sustitucion.fecha == hoy) & (Sustitucion.hora_fin <= ahora))
        ).order_by(Sustitucion.fecha.desc(), Sustitucion.hora_inicio.desc()).limit(10).all()

        sustituciones_pasadas = None  # No se muestran para docentes normales

    return render_template(
        "sustituciones.html",
        grupos=grupos,
        profesores=profesores,
        sustituciones_proximas=sustituciones_proximas,
        ultimas_sustituciones=ultimas_sustituciones if current_user.rol not in ["jefatura", "tic"] else None,
        sustituciones_pasadas=sustituciones_pasadas if current_user.rol in ["jefatura", "tic"] else None
    )

@main_bp.route("/sustituciones/nueva", methods=["POST"])
@login_required
@rol_requerido("jefatura")
def nueva_sustitucion():
    #if current_user.rol != "jefatura":
    #    flash("No tienes permiso para crear sustituciones", "danger")
    #    return redirect(url_for("main.ver_sustituciones"))

    fecha = request.form.get("fecha")
    hora_inicio = request.form.get("hora_inicio")
    hora_fin = request.form.get("hora_fin")
    grupo_id = request.form.get("grupo_id")
    id_sustituido = request.form.get("sustituido_id")
    id_sustituto = request.form.get("sustituto_id")
    observaciones = request.form.get("observaciones")

    fecha_dt = datetime.strptime(fecha, "%Y-%m-%d").date()

    # Crear carpeta de Drive
    #enlace_material = crear_carpeta_sustitucion(id_sustituido, fecha_dt, hora_inicio, grupo_id)
    sustituido = Usuario.query.get(id_sustituido)
    enlace_material = sustituido.enlace_materiales

    sustitucion = Sustitucion(
        sustituido_id=id_sustituido,
        sustituto_id=id_sustituto,
        fecha=fecha_dt,
        hora_inicio=hora_inicio,
        hora_fin=hora_fin,
        grupo_id=grupo_id,
        observaciones=observaciones,
        enlace_drive=enlace_material
    )

    db.session.add(sustitucion)
    db.session.commit()

    # Obtener objetos de usuario y grupo para el SMS
    sustituto = Usuario.query.get(id_sustituto)
    sustituido = Usuario.query.get(id_sustituido)
    grupo = Grupo.query.get(grupo_id)

    # Dentro de tu función de envío de SMS
    confirmar_url = url_for("main.confirmar_sustitucion", sustitucion_id=sustitucion.id, _external=True)

    mensaje = (
        f"⚠️ Jefatura de estudios: "
        f"Tienes sustitución en {grupo.nombre}, "
        f"día {fecha_dt.strftime('%d/%m/%Y')} de {hora_inicio} a {hora_fin}. "
        f"✅ Confirma lectura: {confirmar_url}\n"
        f"📂 Material sustitución: {enlace_material}"
    )

    #telefonos_whatsapp = ["675151146", "657313165"]

    telefono = str(sustituto.telefono)

    #if telefono in telefonos_whatsapp:
    #    status, respuesta = enviar_whatsapp_sustitucion_twilio(telefono, sustitucion)
    #    print("Enviado por WhatsApp")
    #else:
    #    status, respuesta = enviar_sms_esendex(telefono, mensaje)
    #    print("Enviado por SMS (Esendex)")

    #COMENTO LA SIGUIENTE LÍNEA ESPERANDO QUE NOS REGISTREN EL NOMBRE
    #ok, status = enviar_sms_esendex(sustituto.telefono, mensaje)

    #ok, status = enviar_sms_twilio(sustituto.telefono, mensaje)
    #status, respuesta = enviar_whatsapp_sustitucion_twilio(sustituto.telefono, sustitucion)

    # Mostrar por pantalla la respuesta de la API (debug)
    #print(f"Respuesta WhatsApp API (status {status}): {respuesta}", "info")

    # COMENTO EL SIGUIENTE BLOQUE ESPERANDO QUE NOS REGISTREN EL NOMBRE
    #if status:
    #    print("Sustitución creada y mensaje enviado correctamente")
    #else:
    #    print("Sustitución creada, pero ERROR al enviar mensaje")

    # Enviar email
    try:
        msg = Message(
            subject=f"Nueva sustitución · {grupo.nombre} · {fecha_dt.strftime('%d/%m/%Y')}",
            recipients=[correo for correo in [sustituto.email, sustituto.correoeduceuta]
                        if correo],
            html=f"""
            <!DOCTYPE html>
            <html>
            <body style="margin:0; padding:0; background-color:#f4f6f8;
                         font-family:Arial, Helvetica, sans-serif; color:#333333;">

                <table width="100%" cellpadding="0" cellspacing="0"
                       style="background-color:#f4f6f8; padding:30px 10px;">
                    <tr>
                        <td align="center">

                            <table width="600" cellpadding="0" cellspacing="0"
                                   style="max-width:600px; width:100%; background-color:#ffffff;
                                          border-radius:10px; overflow:hidden;
                                          box-shadow:0 2px 8px rgba(0,0,0,0.08);">

                                <!-- Cabecera -->
                                <tr>
                                    <td style="background-color:#2c3e50; padding:25px 30px;">
                                        <h1 style="margin:0; color:#ffffff; font-size:22px;">
                                            Jefatura de Estudios
                                        </h1>
                                        <p style="margin:6px 0 0; color:#dfe6e9; font-size:14px;">
                                            Colegio Concertado Severo Ochoa
                                        </p>
                                    </td>
                                </tr>

                                <!-- Contenido -->
                                <tr>
                                    <td style="padding:30px;">

                                        <h2 style="margin:0 0 20px; color:#2c3e50; font-size:20px;">
                                            Nueva sustitución asignada
                                        </h2>

                                        <p style="font-size:16px; line-height:1.6;">
                                            Hola {sustituto.nombre},
                                        </p>

                                        <p style="font-size:16px; line-height:1.6;">
                                            Se te ha asignado la siguiente sustitución:
                                        </p>

                                        <!-- Datos sustitución -->
                                        <table width="100%" cellpadding="0" cellspacing="0"
                                               style="background-color:#f7f8fa;
                                                      border-radius:8px;
                                                      margin:20px 0;">
                                            <tr>
                                                <td style="padding:20px; line-height:1.9; font-size:15px;">
                                                    <strong>Grupo:</strong> {grupo.nombre}<br>
                                                    <strong>Fecha:</strong> {fecha_dt.strftime('%d/%m/%Y')}<br>
                                                    <strong>Horario:</strong> {hora_inicio} – {hora_fin}
                                                </td>
                                            </tr>
                                        </table>

                                        <p style="font-size:15px; line-height:1.6;">
                                            Por favor, confirma que has recibido y leído esta notificación.
                                        </p>

                                        <!-- Botón confirmar -->
                                        <table cellpadding="0" cellspacing="0" style="margin:25px 0 15px;">
                                            <tr>
                                                <td style="background-color:#2c3e50;
                                                           border-radius:6px;">
                                                    <a href="{confirmar_url}"
                                                       style="display:inline-block;
                                                              padding:13px 22px;
                                                              color:#ffffff;
                                                              text-decoration:none;
                                                              font-weight:bold;
                                                              font-size:15px;">
                                                        Confirmar lectura
                                                    </a>
                                                </td>
                                            </tr>
                                        </table>

                                        <!-- Botón material -->
                                        <table cellpadding="0" cellspacing="0" style="margin:0 0 25px;">
                                            <tr>
                                                <td style="border:1px solid #2c3e50;
                                                           border-radius:6px;">
                                                    <a href="{enlace_material}"
                                                       style="display:inline-block;
                                                              padding:12px 22px;
                                                              color:#2c3e50;
                                                              text-decoration:none;
                                                              font-weight:bold;
                                                              font-size:15px;">
                                                        Consultar material de la sustitución
                                                    </a>
                                                </td>
                                            </tr>
                                        </table>

                                        <p style="font-size:13px; color:#777777; line-height:1.5;">
                                            Si los botones no funcionan, puedes acceder directamente
                                            desde la plataforma del centro.
                                        </p>

                                    </td>
                                </tr>

                                <!-- Pie -->
                                <tr>
                                    <td style="background-color:#f4f6f8;
                                               padding:20px 30px;
                                               text-align:center;
                                               color:#888888;
                                               font-size:12px;
                                               line-height:1.5;">
                                        Este mensaje ha sido generado automáticamente por el
                                        sistema de sustituciones del centro.<br>
                                        No es necesario responder a este correo.
                                    </td>
                                </tr>

                            </table>

                        </td>
                    </tr>
                </table>

            </body>
            </html>
            """
        )
        mail.send(msg)
    except Exception as e:
        print("ERROR EN ENVÍO DE EMAIL:", e)
        flash("Reserva realizada, pero no se pudo enviar el correo: " + str(e), "warning")
    else:
        flash("Reserva realizada correctamente y correo enviado.", "success")

    return redirect(url_for("main.ver_sustituciones"))

@main_bp.route("/sustituciones/cancelar/<int:sustitucion_id>", methods=["POST"])
@login_required
@rol_requerido("jefatura")
def cancelar_sustitucion(sustitucion_id):
    sustitucion = Sustitucion.query.get_or_404(sustitucion_id)
    db.session.delete(sustitucion)
    db.session.commit()
    flash("Sustitución cancelada correctamente.", "success")
    return redirect(url_for("main.ver_sustituciones"))

@main_bp.route("/sustituciones/confirmar/<int:sustitucion_id>", methods=["POST", "GET"])
@login_required
def confirmar_sustitucion(sustitucion_id):
    sustitucion = Sustitucion.query.get_or_404(sustitucion_id)
    if current_user.id != sustitucion.sustituto_id:
        flash("No tienes permiso para confirmar esta sustitución.", "danger")
        return redirect(url_for("main.ver_sustituciones"))

    sustitucion.confirmado = True
    db.session.commit()
    flash("Sustitución confirmada correctamente.", "success")
    return redirect(url_for("main.ver_sustituciones"))

@main_bp.route("/sustituciones/historial")
@login_required
def historial_sustituciones():
    sustituciones = Sustitucion.query.order_by(Sustitucion.fecha.desc(), Sustitucion.hora_inicio).all()
    return render_template("historial_sustituciones.html", sustituciones=sustituciones)
# ╔════════════════════════════════════════════════════════════════════════╗
# ║                          RUTAS DE UBICACIONES                          ║
# ╚════════════════════════════════════════════════════════════════════════╝

@main_bp.route('/ubicaciones')
@login_required
@rol_requerido("tic")
def listado_ubicaciones():
    ubicaciones = Ubicacion.query.order_by(Ubicacion.planta.asc(), Ubicacion.nombre.asc()).all()
    return render_template('ubicaciones.html', ubicaciones=ubicaciones)

@main_bp.route('/actualizar', methods=['POST'])
@login_required
@rol_requerido("tic")
def actualizar_ubicacion():
    data = request.get_json()
    ubicacion_id = data.get('id')
    campo = data.get('campo')
    valor = data.get('valor')

    ubicacion = Ubicacion.query.get(ubicacion_id)
    if ubicacion and hasattr(ubicacion, campo):
        setattr(ubicacion, campo, valor)
        db.session.commit()
        return jsonify({'success': True})
    return jsonify({'success': False}), 400

@main_bp.route("/ubicaciones/nueva", methods=["POST"])
@login_required
@rol_requerido("tic")
def nueva_ubicacion():

    nueva = Ubicacion(
        tipo=request.form.get("tipo"),
        nombre=request.form.get("nombre"),
        numero_puerta=request.form.get("numero_puerta"),
        planta=request.form.get("planta"),
        observaciones=request.form.get("observaciones")
    )
    db.session.add(nueva)
    db.session.commit()
    return redirect(url_for('main.listado_ubicaciones'))

# ╔════════════════════════════════════════════════════════════════════════╗
# ║                           RUTAS DE UBICACIONES                         ║
# ╚════════════════════════════════════════════════════════════════════════╝
@main_bp.route('/ubicaciones')
@login_required
@rol_requerido("tic")
def ver_ubicaciones():
    ubicaciones = Ubicacion.query.order_by(Ubicacion.planta, Ubicacion.numero_puerta, Ubicacion.nombre).all()
    return render_template(
        'material/ubicaciones.html',
        ubicaciones=ubicaciones,
        vista_actual='ubicaciones'
    )

@main_bp.route('/ubicaciones/guardar-cambios', methods=['POST'])
@login_required
@rol_requerido("tic")
def guardar_cambios_ubicaciones():
    data = request.json

    try:
        for item in data:
            ubicacion = Ubicacion.query.get(item.get('id'))
            if not ubicacion:
                continue

            for campo in ['tipo', 'nombre', 'numero_puerta', 'observaciones', 'planta']:
                if campo in item:
                    valor = item[campo]
                    if valor == '':
                        valor = None
                    setattr(ubicacion, campo, valor)

        db.session.commit()
        return jsonify(success=True)

    except Exception as e:
        db.session.rollback()
        return jsonify(success=False, error=str(e)), 500


# ╔════════════════════════════════════════════════════════════════════════╗
# ║                           RUTAS DE EQUIPOS                             ║
# ╚════════════════════════════════════════════════════════════════════════╝

@main_bp.route('/portatiles')
@login_required
@rol_requerido("tic")
def ver_portatiles():
    filtro = request.args.get('filtro')

    query = Dispositivo.query.filter_by(tipo='portatil')

    if filtro:
        query = query.join(Ubicacion).filter(Ubicacion.nombre == f'CARRO PORTÁTILES {filtro}')

    portatiles = query.order_by(Dispositivo.etiqueta).all()
    ubicaciones = Ubicacion.query.order_by(Ubicacion.planta, Ubicacion.numero_puerta).all()

    return render_template('material/portatiles.html', vista_actual='portatiles', portatiles=portatiles, filtro=filtro, ubicaciones=ubicaciones)

@main_bp.route('/dispositivos/actualizar-multiple', methods=['POST'])
@login_required
@rol_requerido("tic")
def actualizar_multiples_dispositivos():
    data = request.get_json()

    try:
        for item in data:
            dispositivo = Dispositivo.query.get(item.get('id'))

            if not dispositivo:
                continue

            for campo in [
                'etiqueta',
                'numero_serie',
                'estado',
                'ubicacion_id',
                'marca',
                'modelo',
                'observaciones'
            ]:
                if campo in item:
                    valor = item[campo]

                    if campo == 'ubicacion_id':
                        valor = int(valor) if valor else None
                    else:
                        valor = valor if valor != '' else None

                    setattr(dispositivo, campo, valor)

            # Sincronizar nombre con etiqueta
            if 'etiqueta' in item:
                dispositivo.nombre = item.get('etiqueta') or None

        db.session.commit()
        return jsonify(success=True)

    except Exception as e:
        db.session.rollback()
        return jsonify(success=False, error=str(e)), 500

@main_bp.route('/sobremesa')
@login_required
@rol_requerido("tic")
def ver_sobremesa():
    filtro = request.args.get('filtro')

    query = Dispositivo.query.options(joinedload(Dispositivo.ubicacion)).filter_by(tipo='sobremesa')

    if filtro:
        query = query.join(Ubicacion).filter(Ubicacion.nombre == f'SOBREMESA {filtro}')

    sobremesas = query.order_by(Dispositivo.etiqueta).all()
    ubicaciones = Ubicacion.query.order_by(Ubicacion.nombre).all()

    return render_template('material/sobremesa.html', vista_actual='sobremesas', sobremesas=sobremesas, filtro=filtro, ubicaciones=ubicaciones)

@main_bp.route('/allinone')
@login_required
@rol_requerido("tic")
def ver_allinone():
    allinones = Dispositivo.query.filter_by(tipo='allinone').order_by(Dispositivo.nombre).all()
    ubicaciones = Ubicacion.query.order_by(Ubicacion.nombre).all()
    return render_template('material/allinone.html', vista_actual='allinones', allinones=allinones, ubicaciones=ubicaciones)

@main_bp.route('/tablets')
@login_required
@rol_requerido("tic")
def ver_tablets():
    filtro = request.args.get('filtro')
    query = Dispositivo.query.options(joinedload(Dispositivo.ubicacion)).filter_by(tipo='tablet')

    if filtro == '1':
        query = query.join(Ubicacion).filter(Ubicacion.nombre == 'CARRO TABLETS 1')
    elif filtro == '2':
        query = query.join(Ubicacion).filter(Ubicacion.nombre == 'CARRO TABLETS 2')

    tablets = query.order_by(Dispositivo.nombre).all()
    ubicaciones = Ubicacion.query.order_by(Ubicacion.nombre).all()
    return render_template('material/tablets.html', vista_actual='tablets', tablets=tablets, ubicaciones=ubicaciones, filtro=filtro)

@main_bp.route('/pizarras')
@login_required
@rol_requerido("tic")
def ver_pizarras():
    query = Dispositivo.query.filter_by(tipo='pizarra')

    pizarras = query.order_by(Dispositivo.id).all()
    ubicaciones = Ubicacion.query.order_by(Ubicacion.nombre).all()
    return render_template("material/pizarras.html", vista_actual='pizarras', pizarras=pizarras, ubicaciones=ubicaciones)

@main_bp.route('/robotica')
@login_required
@rol_requerido("tic")
def ver_robotica():
    robotica = Dispositivo.query.filter_by(tipo='robotica').order_by(Dispositivo.nombre).all()
    ubicaciones = Ubicacion.query.order_by(Ubicacion.nombre).all()
    return render_template(
        'material/robotica.html',
        vista_actual='robotica',
        robotica=robotica,
        ubicaciones=ubicaciones
    )

@main_bp.route('/inventario')
@login_required
@rol_requerido("tic")
def ver_inventario():
    dispositivos = Dispositivo.query.options(joinedload(Dispositivo.ubicacion)).all()

    tipos_raw = db.session.query(Dispositivo.tipo).distinct().all()
    estados_raw = db.session.query(Dispositivo.estado).distinct().all()

    tipos = sorted([t[0] for t in tipos_raw if t[0]])
    estados = sorted([e[0] for e in estados_raw if e[0]])

    return render_template(
        'material/inventario.html',
        dispositivos=dispositivos,
        tipos=tipos,
        estados=estados,
        vista_actual='inventario'
    )

@main_bp.route('/dispositivos/eliminar/<int:id>', methods=['POST'])
@login_required
@rol_requerido("tic")
def eliminar_dispositivo(id):
    try:
        dispositivo = Dispositivo.query.get_or_404(id)
        db.session.delete(dispositivo)
        db.session.commit()
        return jsonify(success=True)
    except Exception as e:
        db.session.rollback()
        return jsonify(success=False, error=str(e)), 500

@main_bp.route('/dispositivos/nuevo', methods=['GET', 'POST'])
@login_required
@rol_requerido("tic")
def nuevo_dispositivo():
    if request.method == 'POST':
        try:
            dispositivo = Dispositivo(
                tipo=request.form.get("tipo"),
                nombre=request.form.get("nombre"),
                etiqueta=request.form.get("etiqueta"),
                numero_serie=request.form.get("numero_serie"),
                estado=request.form.get("estado"),
                ubicacion_id=request.form.get("ubicacion_id"),
                marca=request.form.get("marca"),
                modelo=request.form.get("modelo"),
                observaciones=request.form.get("observaciones")
            )

            db.session.add(dispositivo)
            db.session.commit()

            return redirect(url_for('main.ver_inventario'))

        except Exception as e:
            db.session.rollback()
            return f"Error: {e}"

    ubicaciones = Ubicacion.query.all()
    return render_template("material/nuevo_dispositivo.html", ubicaciones=ubicaciones)

# ╔════════════════════════════════════════════════════════════════════════╗
# ║                            RUTAS DE RESERVAS                           ║
# ╚════════════════════════════════════════════════════════════════════════╝

@main_bp.route("/asignar-dispositivos/<int:reserva_id>", methods=["GET", "POST"])
@login_required
def asignar_dispositivos(reserva_id):
    # Diccionario para filtros visuales
    CARROS = {
        "p1": 39,  # Carro portátiles 1
        "p2": 40,
        "p3": 43,
        "t1": 41,  # Carro tablets 1
        "t2": 42
    }

    # Listas de IDs de ubicación por tipo de equipo
    CARROS_PORTATILES = [39, 40, 43]
    CARROS_TABLETS = [41, 42]

    reserva = ReservaInformatica.query.get_or_404(reserva_id)
    filtro = request.args.get("filtro")

    # Determinar los carros válidos según tipo de equipo
    if reserva.tipo_equipo.lower() == "portátil":
        ubicaciones_validas = CARROS_PORTATILES
    elif reserva.tipo_equipo.lower() == "tablet":
        ubicaciones_validas = CARROS_TABLETS
    else:
        ubicaciones_validas = []

    # Construir consulta filtrando por tipo y ubicaciones válidas
    query = Dispositivo.query.filter(
        Dispositivo.tipo == reserva.tipo_equipo,
        Dispositivo.estado == 'activo',
        Dispositivo.ubicacion_id.in_(ubicaciones_validas)
    )

    # Aplicar filtro por carro específico si se indica (como 'p1', 't2', etc.)
    if filtro in CARROS:
        query = query.filter(Dispositivo.ubicacion_id == CARROS[filtro])

    dispositivos = query.all()

    # Buscar dispositivos ocupados en otras reservas en la misma fecha y franja
    reservas_misma_hora = ReservaInformatica.query.filter(
        ReservaInformatica.fecha == reserva.fecha,
        ReservaInformatica.franja_horaria == reserva.franja_horaria,
        ReservaInformatica.estado == "ACEPTADA",
        ReservaInformatica.id != reserva.id
    ).all()

    dispositivos_ocupados = set()
    for r in reservas_misma_hora:
        dispositivos_ocupados.update([d.id for d in r.dispositivos])

    # Procesar asignación si es POST
    if request.method == "POST":
        ids = request.form.getlist("dispositivos")
        seleccionados = Dispositivo.query.filter(Dispositivo.id.in_(ids)).all()
        reserva.dispositivos = seleccionados
        reserva.estado = "ACEPTADA"
        db.session.commit()
        enviar_correo_reserva_material(reserva, "ACEPTADA")
        return redirect(url_for("main.reservas_material"))

    return render_template("reserva_material/asignar_dispositivos.html",
                           reserva=reserva,
                           dispositivos=dispositivos,
                           dispositivos_ocupados=dispositivos_ocupados,
                           filtro=filtro,
                           carros=CARROS)

@main_bp.route("/denegar-reserva", methods=["POST"])
@login_required
def denegar_reserva():
    if current_user.rol not in ["tic", "jefatura"]:
        abort(403)
    reserva_id = request.form.get("reserva_id")
    reserva = ReservaInformatica.query.get_or_404(reserva_id)
    reserva.estado = "DENEGADA"
    db.session.commit()
    enviar_correo_reserva_material(reserva, "DENEGADA")
    return redirect(url_for("main.reservas_material"))

@main_bp.route('/descargar-hoja/<int:reserva_id>')
@login_required
def descargar_hoja(reserva_id):
    reserva = ReservaInformatica.query.get_or_404(reserva_id)

    if not reserva.hoja_firmada_id:
        flash("No hay hoja firmada disponible para esta reserva", "danger")
        return redirect(url_for('main.reservas_material'))

    drive_service = build_drive_service()

    try:
        # Obtener enlace de descarga (webContentLink solo si archivo es público)
        file = drive_service.files().get(
            fileId=reserva.hoja_firmada_id,
            fields='webContentLink',
            supportsAllDrives=True
        ).execute()

        return redirect(file['webContentLink'])

    except Exception as e:
        flash("No se pudo descargar el archivo desde Google Drive", "danger")
        return redirect(url_for('main.reservas_material'))

@main_bp.route("/ver-hoja/<int:reserva_id>")
@login_required
def ver_hoja(reserva_id):
    reserva = ReservaInformatica.query.get_or_404(reserva_id)
    if not reserva.hoja_firmada:
        abort(404)

    ruta = os.path.join(current_app.config['UPLOAD_FOLDER'], reserva.hoja_firmada)
    return send_file(ruta, mimetype='application/pdf', as_attachment=False)

# ╔════════════════════════════════════════════════════════════════════════╗
# ║                          RUTAS DE INCIDENCIAS                          ║
# ╚════════════════════════════════════════════════════════════════════════╝

@main_bp.route('/incidencias/nueva', methods=['GET', 'POST'])
@login_required
def nueva_incidencia():
    es_tic = current_user.rol == 'tic'
    if request.method == 'POST':
        ubicacion = request.form['ubicacion']
        equipo = request.form.get('equipo_id')  if es_tic else None
        descripcion = request.form['descripcion']

        nueva = Incidencia(
            ubicacion=ubicacion,
            equipo_id=equipo,
            descripcion=descripcion,
            docente_id=current_user.id
        )
        db.session.add(nueva)
        db.session.commit()
        flash('Incidencia registrada correctamente.', 'success')
        enviar_correo_incidencia(nueva, current_user)
        return redirect(url_for('main.mostrar_incidencias'))

    equipos = Dispositivo.query.all()
    equipos_json = [
        {
            'id': e.id,
            'nombre': e.nombre,
            'tipo': e.tipo,
            'ubicacion': e.ubicacion.nombre if e.ubicacion else 'Sin ubicación'
        }
        for e in equipos
    ]

    return render_template('incidencias/nueva.html',
                           es_tic=es_tic,
                           equipos_json=equipos_json)

@main_bp.route('/incidencias/<int:id>/cancelar', methods=['POST'])
@login_required
def cancelar_incidencia(id):
    incidencia = Incidencia.query.get_or_404(id)
    if incidencia.docente_id != current_user.id:
        abort(403)
    incidencia.estado = 'Cancelada'
    db.session.commit()
    flash('Incidencia cancelada.', 'warning')
    return redirect(url_for('main.mostrar_incidencias'))

@main_bp.route('/incidencias')
@login_required
def mostrar_incidencias():
    if current_user.rol == 'tic':
        incidencias = Incidencia.query.order_by(Incidencia.fecha_hora.desc()).all()
    else:
        incidencias = Incidencia.query.filter_by(docente_id=current_user.id).order_by(Incidencia.fecha_hora.desc()).all()

    # Crear diccionario con id y nombre de todos los usuarios
    usuarios = Usuario.query.all()
    usuarios_dict = {u.id: u.nombre for u in usuarios}

    return render_template('incidencias/listado.html',
                           incidencias=incidencias,
                           es_tic=(current_user.rol == 'tic'),
                           usuarios_dict=usuarios_dict)

@main_bp.route('/incidencias/<int:id>/editar', methods=['GET', 'POST'])
@login_required
def editar_incidencia(id):
    incidencia = Incidencia.query.get_or_404(id)
    es_tic = current_user.rol == 'tic'

    if current_user.id != incidencia.docente_id and not es_tic:
        abort(403)

    equipo_actual = incidencia.equipo
    tipo_equipo_actual = equipo_actual.tipo if equipo_actual else ""
    estado_anterior = incidencia.estado

    if request.method == 'POST':
        incidencia.ubicacion = request.form['ubicacion']
        equipo_id_str = request.form['equipo']
        incidencia.equipo_id = int(equipo_id_str) if equipo_id_str else None
        incidencia.descripcion = request.form['descripcion']

        if es_tic:
            incidencia.estado = request.form['estado']
            incidencia.prioridad = request.form['prioridad']

        db.session.commit()
        flash("Cambios guardados correctamente.", "success")
        return redirect(url_for('main.mostrar_incidencias'))

    # Obtener todos los equipos y pasarlos en formato JSON
    equipos = Dispositivo.query.all()
    equipos_json = [
        {'id': e.id, 'nombre': e.nombre, 'ubicacion': e.ubicacion, 'tipo': e.tipo}
        for e in equipos
    ]

    # Crear diccionario de usuarios para mostrar nombres de autores en los comentarios
    usuarios = Usuario.query.all()
    usuarios_dict = {u.id: u.nombre for u in usuarios}

    return render_template('incidencias/editar.html',
                           incidencia=incidencia,
                           es_tic=es_tic,
                           tipo_equipo_actual=tipo_equipo_actual,
                           equipos_json=equipos_json,
                           usuarios_dict=usuarios_dict)

    # Obtener todos los equipos y pasarlos en formato JSON
    equipos = Dispositivo.query.all()
    equipos_json = [
        {'id': e.id, 'nombre': e.nombre, 'ubicacion': e.ubicacion, 'tipo': e.tipo}
        for e in equipos
    ]
    print(equipos_json)

    return render_template('incidencias/editar.html',
                           incidencia=incidencia,
                           es_tic=es_tic,
                           tipo_equipo_actual=tipo_equipo_actual,
                           equipos_json=equipos_json)

@main_bp.route('/incidencias/<int:incidencia_id>/comentario', methods=['POST'])
@login_required
def nuevo_comentario_incidencia(incidencia_id):
    if current_user.rol != 'tic':
        abort(403)

    incidencia = Incidencia.query.get_or_404(incidencia_id)
    contenido = request.form['contenido']

    nuevo_comentario = ComentarioIncidencia(
        contenido=contenido,
        autor_id=current_user.id,
        incidencia_id=incidencia.id
    )
    db.session.add(nuevo_comentario)
    db.session.commit()

    # Enviar notificación al docente que creó la incidencia
    enviar_correo_comentario_incidencia(
        comentario=nuevo_comentario,
        incidencia=incidencia,
        autor=current_user,
        destinatario=incidencia.docente
    )

    flash('Comentario añadido correctamente.', 'success')
    return redirect(url_for('main.editar_incidencia', id=incidencia_id))

# ╔════════════════════════════════════════════════════════════════════════╗
# ║                         RUTAS DE MANTENIMIENTO                         ║
# ╚════════════════════════════════════════════════════════════════════════╝
@main_bp.route('/mantenimiento')
@login_required
def listar_incidencias_mantenimiento():
    if current_user.rol in ['tic', 'jefatura']:
        pendientes = IncidenciaMantenimiento.query.filter(IncidenciaMantenimiento.estado != 'Resuelta').order_by(IncidenciaMantenimiento.fecha_hora.desc()).all()
        resueltas = IncidenciaMantenimiento.query.filter_by(estado='Resuelta').order_by(IncidenciaMantenimiento.fecha_hora.desc()).paginate(per_page=10)
    else:
        pendientes = IncidenciaMantenimiento.query.filter_by(docente_id=current_user.id).filter(IncidenciaMantenimiento.estado != 'Resuelta').order_by(IncidenciaMantenimiento.fecha_hora.desc()).all()
        resueltas = IncidenciaMantenimiento.query.filter_by(docente_id=current_user.id, estado='Resuelta').order_by(IncidenciaMantenimiento.fecha_hora.desc()).paginate(per_page=10)

    usuarios = Usuario.query.all()
    usuarios_dict = {u.id: u.nombre for u in usuarios}

    return render_template('mantenimiento/listado.html',
                           pendientes=pendientes,
                           resueltas=resueltas,
                           usuarios_dict=usuarios_dict,
                           es_admin=(current_user.rol in ['tic', 'jefatura']))

@main_bp.route('/mantenimiento/nueva', methods=['GET', 'POST'])
@login_required
def nueva_incidencia_mantenimiento():
    es_admin = current_user.rol in ['tic', 'jefatura']

    if request.method == 'POST':
        incidencia = IncidenciaMantenimiento(
            ubicacion=request.form['ubicacion'],
            descripcion=request.form['descripcion'],
            docente_id=current_user.id
        )

        if es_admin:
            incidencia.estado = request.form['estado']
            incidencia.prioridad = request.form['prioridad']

        db.session.add(incidencia)
        db.session.commit()
        flash('Incidencia registrada correctamente.', 'success')
        return redirect(url_for('main.listar_incidencias_mantenimiento'))

    return render_template('mantenimiento/nueva.html', es_admin=es_admin)

@main_bp.route('/mantenimiento/<int:id>/editar', methods=['GET', 'POST'])
@login_required
def editar_incidencia_mantenimiento(id):
    incidencia = IncidenciaMantenimiento.query.get_or_404(id)
    es_admin = current_user.rol in ['tic', 'jefatura']

    if current_user.id != incidencia.docente_id and not es_admin:
        abort(403)

    if request.method == 'POST':
        incidencia.ubicacion = request.form['ubicacion']
        incidencia.descripcion = request.form['descripcion']

        if es_admin:
            nuevo_estado = request.form['estado']
            incidencia.estado = nuevo_estado
            incidencia.prioridad = request.form['prioridad']

            # Guardar la fecha de resolución si se marca como resuelta
            if nuevo_estado == 'Resuelta' and not incidencia.fecha_resolucion:
                incidencia.fecha_resolucion = datetime.now()

        db.session.commit()
        flash('Incidencia actualizada correctamente.', 'success')
        return redirect(url_for('main.listar_incidencias_mantenimiento'))

    return render_template('mantenimiento/editar.html',
                           incidencia=incidencia,
                           es_admin=es_admin)

@main_bp.route('/mantenimiento/pdf')
@login_required
def descargar_pdf_mantenimiento():
    if current_user.rol not in ['tic', 'jefatura']:
        abort(403)

    incidencias = IncidenciaMantenimiento.query.filter(IncidenciaMantenimiento.estado != 'Resuelta').order_by(IncidenciaMantenimiento.fecha_hora.desc()).all()

    buffer = io.BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4)
    styles = getSampleStyleSheet()
    elements = []

    elements.append(Paragraph("Listado de incidencias de mantenimiento pendientes", styles['Title']))
    elements.append(Spacer(1, 12))

    for inc in incidencias:
        texto = f"<b>Ubicación:</b> {inc.ubicacion}<br/><b>Descripción:</b> {inc.descripcion}<br/><b>Prioridad:</b> {inc.prioridad}<br/><b>Estado:</b> {inc.estado}<br/><br/>"
        elements.append(Paragraph(texto, styles['Normal']))
        elements.append(Spacer(1, 8))

    doc.build(elements)
    buffer.seek(0)

    return send_file(buffer, as_attachment=True, download_name="incidencias_mantenimiento.pdf", mimetype='application/pdf')

@main_bp.route('/mantenimiento/<int:id>/cancelar', methods=['POST'])
@login_required
def cancelar_incidencia_mantenimiento(id):
    incidencia = IncidenciaMantenimiento.query.get_or_404(id)
    es_admin = current_user.rol in ['tic', 'jefatura']

    # Solo puede cancelar el creador o un admin (TIC o jefatura)
    if current_user.id != incidencia.docente_id and not es_admin:
        abort(403)

    incidencia.estado = 'Cancelada'
    db.session.commit()
    flash('Incidencia cancelada correctamente.', 'success')
    return redirect(url_for('main.listar_incidencias_mantenimiento'))

# ╔════════════════════════════════════════════════════════════════════════╗
# ║                          RUTAS DE ABSENTISMO                           ║
# ╚════════════════════════════════════════════════════════════════════════╝

def calcular_anio_academico(mes):
    """Devuelve el año académico al que pertenece un mes del curso."""
    mes = mes.lower()
    ahora = datetime.now()
    if mes in ["septiembre", "octubre", "noviembre", "diciembre"]:
        return 2026
    else:
        return 2027

@main_bp.route("/absentismo")
@login_required
def ver_absentismo():

    meses_validos = ["septiembre", "octubre", "noviembre", "diciembre",
                     "enero", "febrero", "marzo", "abril", "mayo", "junio"]

    mes_actual = datetime.now().strftime("%B").lower()
    if mes_actual not in meses_validos:
        mes_actual = "septiembre"

    return redirect(url_for("main.ver_absentismo_mes", mes=mes_actual))

@main_bp.route('/absentismo/<mes>')
@login_required
def ver_absentismo_mes(mes):
    from datetime import datetime

    # Año académico real, dependiendo del mes
    anio_actual = calcular_anio_academico(mes)
    print(f"DEBUG: mes={mes}, anio={anio_actual}", flush=True)

    todos_los_grupos = Grupo.query.order_by(Grupo.orden).all()

    meses = ["septiembre", "octubre", "noviembre", "diciembre",
             "enero", "febrero", "marzo", "abril", "mayo", "junio"]

    informes = (
        InformeFaltas.query
        .options(selectinload(InformeFaltas.alumnos))
        .filter_by(mes=mes, anio=anio_actual)
        .all()
    )

    informes_por_grupo = {i.grupo_id: i for i in informes}
    print("informes_por_grupo:", informes_por_grupo)
    for grupo_id, informe in informes_por_grupo.items():
        print(f"Grupo ID: {grupo_id}")
        print(f"Informe ID: {informe.id}")
        print(f"Número de alumnos en informe: {len(informe.alumnos)}")
        for ia in informe.alumnos:
            print(
                f"  Alumno ID: {ia.alumno_id}, CJ: {ia.faltas_justificadas}, CI: {ia.faltas_injustificadas}, %CI: {ia.porcentaje_injustificadas}")


    return render_template(
            'absentismo/listado_absentismo.html',
            mes_actual=mes,
            anio_actual=anio_actual,
            grupos=todos_los_grupos,
            informes_por_grupo=informes_por_grupo,
            meses=meses
        )

def normalizar(texto):
    if not texto:
        return ''
    texto = unicodedata.normalize('NFKD', texto)
    texto = ''.join(c for c in texto if not unicodedata.combining(c))
    texto = texto.upper()
    texto = re.sub(r'\s+', ' ', texto)  # Elimina espacios repetidos
    texto = texto.replace(',', '')      # Elimina comas
    return texto.strip()

@main_bp.route('/exportar-absentismo')
@login_required
def exportar_absentismo():
    if current_user.rol not in ['tic', 'jefatura']:
        flash('No tienes permiso para exportar este informe.', 'danger')
        return redirect(url_for('main.ver_absentismo'))

    query = """
        SELECT
            g.nombre AS grupo,
            CONCAT(a.apellidos, ', ', a.nombre) AS alumno,
            SUM(ia.faltas_justificadas) AS faltas_justificadas,
            SUM(ia.faltas_injustificadas) AS faltas_injustificadas,
            SUM(ia.faltas_justificadas + ia.faltas_injustificadas) AS total_faltas,
            ROUND(
                100 * SUM(ia.faltas_justificadas + ia.faltas_injustificadas) / 176,
                2
            ) AS porcentaje_absentismo,
            CASE
                WHEN ROUND(
                    100 * SUM(ia.faltas_justificadas + ia.faltas_injustificadas) / 176,
                    2
                ) >= 20 THEN 1
                ELSE 0
            END AS absentista
        FROM informe_alumno ia
        JOIN alumnos a ON a.id = ia.alumno_id
        JOIN grupos g ON g.id = a.grupo_id
        JOIN informe_faltas inf ON inf.id = ia.informe_id
        WHERE (
            (inf.anio = 2026 AND inf.mes IN ('septiembre', 'octubre', 'noviembre', 'diciembre'))
            OR
            (inf.anio = 2027 AND inf.mes IN ('enero', 'febrero', 'marzo', 'abril', 'mayo', 'junio'))
        )
        GROUP BY g.id, a.id
        ORDER BY g.orden, g.nombre, porcentaje_absentismo DESC;
    """

    df = pd.read_sql(query, db.engine)

    output = BytesIO()

    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, sheet_name='Absentismo 2026-2027', index=False)

    output.seek(0)

    return send_file(
        output,
        as_attachment=True,
        download_name='absentismo_2026_2027.xlsx',
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )

'''
@main_bp.route('/subir-informe/<int:grupo_id>/<mes>', methods=['POST'])
@login_required
def subir_informe(grupo_id, mes):
    grupo = Grupo.query.get_or_404(grupo_id)
    anio = 2025 if mes in ['septiembre', 'octubre', 'noviembre', 'diciembre'] else 2026

    archivo = request.files.get('archivo')
    if not archivo or archivo.filename == '':
        flash("Debes seleccionar un archivo CSV", "danger")
        return redirect(url_for('main.ver_absentismo_mes', mes=mes))

    filename = secure_filename(archivo.filename)
    carpeta_destino = Path(current_app.config['UPLOAD_FOLDER']) / str(anio) / mes
    # Genera ruta completa
    ruta_completa = carpeta_destino / filename

    archivo.save(str(ruta_completa))

    # Intentar leer CSV
    try:
        df = pd.read_csv(ruta_completa, encoding='utf-8', sep=',', dtype=str)
    except UnicodeDecodeError:
        try:
            df = pd.read_csv(ruta_completa, encoding='latin1', sep=',', dtype=str)
        except Exception:
            flash("Error al leer el archivo. Asegúrate de que es un CSV separado por ','", "danger")
            return redirect(url_for('main.ver_absentismo_mes', mes=mes))
    except Exception:
        flash("Error al leer el archivo. Asegúrate de que es un CSV separado por ','", "danger")
        return redirect(url_for('main.ver_absentismo_mes', mes=mes))

    # Normalizar cabeceras si vienen mal
    df.columns = [col.strip().strip('"') for col in df.columns]

    # Comprobar que existe la columna "Alumno/a"
    if "Alumno/a" not in df.columns:
        print("El archivo no contiene una columna 'Alumno/a'")
        flash("El archivo no contiene una columna 'Alumno/a'", "danger")
        return redirect(url_for('main.ver_absentismo_mes', mes=mes))

    # Crear o recuperar informe
    informe = InformeFaltas.query.filter_by(grupo_id=grupo.id, mes=mes, anio=anio).first()
    if not informe:
        informe = InformeFaltas(grupo_id=grupo.id, mes=mes, anio=anio, archivo_csv=filename)
        db.session.add(informe)
        db.session.commit()

    # Borrar registros anteriores del informe
    InformeAlumno.query.filter_by(informe_id=informe.id).delete()

    # Crear diccionario de alumnos del grupo por nombre completo normalizado
    alumnos_dict = {
        normalizar(f"{a.apellidos}, {a.nombre}"): a
        for a in Alumno.query.filter_by(grupo_id=grupo.id).all()
    }

    registros_insertados = 0

    columnas_fecha = df.columns[1:]
    dias_lectivos_totales = len(columnas_fecha)

    for _, fila in df.iterrows():
        nombre_completo = fila.get("Alumno/a", "").strip()
        clave = normalizar(nombre_completo)

        alumno = None
        for clave_db, a in alumnos_dict.items():
            if normalizar(a.nombre) in clave and normalizar(a.apellidos) in clave:
                alumno = a
                break

        if not alumno:
            continue  # Alumno no encontrado en este grupo

        # Tomar solo las columnas de fechas
        valores = fila[columnas_fecha]

        # Normalizar: mayúsculas + quitar espacios
        valores = [str(v).strip().upper() for v in valores]

        # Contar tipos de faltas
        cj = valores.count('J')
        ci = valores.count('I')

        # Calcular % CI sobre días lectivos
        porcentaje = (ci / dias_lectivos_totales * 100) if dias_lectivos_totales > 0 else 0
        absentista = porcentaje >= 20

        db.session.add(InformeAlumno(
            informe_id=informe.id,
            alumno_id=alumno.id,
            faltas_justificadas=cj,
            faltas_injustificadas=ci,
            porcentaje_injustificadas=porcentaje,
            absentista=absentista
        ))
        registros_insertados += 1

    db.session.commit()
    db.session.refresh(informe)

    print("registros_insertados:", registros_insertados)

    if registros_insertados == 0:
        flash("Archivo subido pero no se han encontrado coincidencias de alumnos", "warning")
    else:
        flash(f"Informe subido correctamente. {registros_insertados} alumnos procesados.", "success")

    return redirect(url_for("main.ver_absentismo_mes", mes=mes))
'''

@main_bp.route('/subir-informe/<int:grupo_id>/<mes>', methods=['POST'])
@login_required
def subir_informe(grupo_id, mes):
    grupo = Grupo.query.get_or_404(grupo_id)
    anio = 2025 if mes in ['septiembre', 'octubre', 'noviembre', 'diciembre'] else 2026

    archivo = request.files.get('archivo')
    if not archivo or archivo.filename == '':
        flash("Debes seleccionar un archivo CSV", "danger")
        return redirect(url_for('main.ver_absentismo_mes', mes=mes))

    filename = secure_filename(archivo.filename)
    carpeta_destino = Path(current_app.config['UPLOAD_FOLDER']) / str(anio) / mes
    carpeta_destino.mkdir(parents=True, exist_ok=True)
    ruta_completa = carpeta_destino / filename
    archivo.save(str(ruta_completa))

    # Leer CSV
    try:
        df = pd.read_csv(ruta_completa, encoding='utf-8', sep=',', dtype=str)
    except UnicodeDecodeError:
        df = pd.read_csv(ruta_completa, encoding='latin1', sep=',', dtype=str)

    df.columns = [col.strip().strip('"') for col in df.columns]

    if "Alumno/a" not in df.columns:
        flash("El archivo no contiene una columna 'Alumno/a'", "danger")
        return redirect(url_for('main.ver_absentismo_mes', mes=mes))

    # Normalizamos nombres y eliminamos duplicados en el CSV
    df["Alumno/a"] = df["Alumno/a"].astype(str).str.strip().str.upper()
    df = df.drop_duplicates(subset=["Alumno/a"])

    # Buscar o crear informe
    informe = InformeFaltas.query.filter_by(grupo_id=grupo.id, mes=mes, anio=anio).first()

    if not informe:
        informe = InformeFaltas(grupo_id=grupo.id, mes=mes, anio=anio, archivo_csv=filename)
        db.session.add(informe)
        db.session.flush()
    else:
        # Elimina registros antiguos de ese informe
        InformeAlumno.query.filter_by(informe_id=informe.id).delete()
        db.session.flush()

    informe.archivo_csv = filename

    alumnos = Alumno.query.filter_by(grupo_id=grupo.id).all()
    columnas_fecha = df.columns[1:]
    dias_lectivos_totales = len(columnas_fecha)
    registros_insertados = 0

    for _, fila in df.iterrows():
        texto_csv = normalizar(fila.get("Alumno/a", "").strip())
        alumno_encontrado = None
        posibles = []

        for a in alumnos:
            nombre_bd = normalizar(a.nombre)
            apellidos_bd = normalizar(a.apellidos)
            apellidos_bd_lista = apellidos_bd.split()

            nombre_completo_bd = normalizar(f"{apellidos_bd} {nombre_bd}")  # sin coma

            if nombre_completo_bd == texto_csv:
                alumno_encontrado = a
                break

            # Coincidencia parcial: nombre + primer apellido
            primer_apellido = apellidos_bd_lista[0] if apellidos_bd_lista else ""
            if nombre_bd in texto_csv and primer_apellido in texto_csv:
                posibles.append(a)

        # Si no hay coincidencia exacta, probamos con la parcial si es segura
        if not alumno_encontrado:
            if len(posibles) == 1:
                alumno_encontrado = posibles[0]
            elif len(posibles) > 1:
                print(f"[AMBIGUO] {texto_csv} coincide parcialmente con varios alumnos:")
                for p in posibles:
                    print(f"  - {p.nombre} {p.apellidos}")
            else:
                print(f"[NO COINCIDE] {texto_csv} -> No se encontró coincidencia en grupo {grupo.id}")
                continue

        #valores = [str(v).strip().upper() for v in fila[columnas_fecha]]
        #cj = valores.count('J')
        #ci = valores.count('I')
        #porcentaje = (ci / dias_lectivos_totales * 100) if dias_lectivos_totales > 0 else 0
        #absentista = porcentaje >= 20

        valores = [str(v).strip().upper() for v in fila[columnas_fecha]]

        # Normalizar valores
        valores = ['CJ' if v == 'J' else 'CI' if v == 'I' else v for v in valores]

        cj = valores.count('CJ')
        ci = valores.count('CI')

        porcentaje = (ci / dias_lectivos_totales * 100) if dias_lectivos_totales > 0 else 0
        absentista = porcentaje >= 20

        # Antes de insertar, aseguramos que no existe ya ese par
        existente = InformeAlumno.query.filter_by(
            informe_id=informe.id,
            alumno_id=alumno_encontrado.id
        ).first()

        if not existente:
            db.session.add(InformeAlumno(
                informe_id=informe.id,
                alumno_id=alumno_encontrado.id,
                faltas_justificadas=cj,
                faltas_injustificadas=ci,
                porcentaje_injustificadas=porcentaje,
                absentista=absentista
            ))
            registros_insertados += 1

    db.session.commit()

    if registros_insertados == 0:
        flash("Archivo subido pero no se han encontrado coincidencias de alumnos", "warning")
    else:
        flash(f"Informe subido correctamente. {registros_insertados} alumnos procesados.", "success")

    return redirect(url_for("main.ver_absentismo_mes", mes=mes))

@main_bp.route('/absentismo/<mes>/grupo/<int:grupo_id>')
@login_required
def ver_informe_grupo(mes, grupo_id):
    anio = calcular_anio_academico(mes)
    grupo = Grupo.query.get_or_404(grupo_id)
    informe = (
        InformeFaltas.query
        .options(selectinload(InformeFaltas.alumnos).selectinload(InformeAlumno.alumno))
        .filter_by(grupo_id=grupo_id, mes=mes, anio=anio)
        .first()
    )
    if not informe:
        flash("No se encontró el informe para este grupo y mes.", "warning")
        return redirect(url_for('main.ver_absentismo_mes', mes=mes))

    # Ordenar por apellidos del alumno
    alumnos_ordenados = sorted(
        informe.alumnos,
        key=lambda ia: ((ia.alumno.apellidos or '').upper(), (ia.alumno.nombre or '').upper())
    )

    total_alumnos_grupo = Alumno.query.filter_by(
        grupo_id=grupo_id,
        activo=True
    ).count()

    return render_template(
        'absentismo/informe_grupo.html',
        grupo=grupo,
        mes=mes,
        anio=anio,
        informe=informe,
        alumnos=alumnos_ordenados,
        total_alumnos_grupo=total_alumnos_grupo
    )

@main_bp.route('/descargar-informe/<int:grupo_id>/<mes>')
@login_required
def descargar_informe(grupo_id, mes):
    anio_actual = calcular_anio_academico(mes)

    informe = InformeFaltas.query.filter_by(grupo_id=grupo_id, mes=mes, anio=anio_actual).first()

    print(f"Informe ID: {informe.id} | Grupo: {informe.grupo.nombre} | Mes: {mes} | Año: {anio_actual}")
    print(f"Número de alumnos en el informe: {len(informe.alumnos)}")
    for entrada in informe.alumnos:
        print(f"- {entrada.alumno.nombre} {entrada.alumno.apellidos} (ID alumno: {entrada.alumno.id})")

    if not informe:
        flash("No se encontró el informe solicitado.", "warning")
        return redirect(url_for("main.ver_absentismo_mes", mes=mes))

    # Crear un Excel
    wb = Workbook()
    ws = wb.active
    ws.title = "Informe de absentismo"

    # Encabezados
    encabezados = ["Alumno", "Faltas justificadas", "Faltas injustificadas", "% Injustificadas"]
    ws.append(encabezados)

    # Estilos
    fill_amarillo = PatternFill(start_color="FFFACD", end_color="FFFACD", fill_type="solid")  # amarillo
    fill_rojo = PatternFill(start_color="FFC7CE", end_color="FFC7CE", fill_type="solid")      # rojo

    # Ordenar los alumnos por apellido
    alumnos_ordenados = sorted(informe.alumnos, key=lambda e: e.alumno.apellidos.upper())

    for entrada in alumnos_ordenados:
        alumno = entrada.alumno
        porcentaje = entrada.porcentaje_injustificadas

        # Formato de nombre: "APELLIDOS, Nombre"
        nombre_completo = f"{alumno.apellidos.upper()}, {alumno.nombre}"

        # Añadir fila
        ws.append([
            nombre_completo,
            entrada.faltas_justificadas,
            entrada.faltas_injustificadas,
            None  # % CI se añade aparte para formatearlo bien
        ])

        # Obtener la fila actual
        fila_actual = ws.max_row

        # Escribir % CI como número formateado
        celda_porcentaje = ws.cell(row=fila_actual, column=4)
        celda_porcentaje.value = round(porcentaje / 100, 4)
        celda_porcentaje.number_format = '0.0%'

        # Colorear fila si procede
        if porcentaje >= 10:
            color = fill_rojo if porcentaje > 25 else fill_amarillo
            for cell in ws[fila_actual]:
                cell.fill = color

    # Ajustar ancho de columnas
    for col in ws.columns:
        max_length = max(len(str(cell.value)) for cell in col if cell.value)
        ws.column_dimensions[col[0].column_letter].width = max_length + 2

    # Guardar en memoria
    output = BytesIO()
    wb.save(output)
    output.seek(0)

    nombre_grupo = informe.grupo.nombre.replace(" ", "_")
    filename = f"informe_{nombre_grupo}_{mes}_{anio_actual}.xlsx"

    return send_file(
        output,
        download_name=filename,
        as_attachment=True,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )

@main_bp.route('/borrar-informe/<int:grupo_id>/<mes>', methods=['POST'])
@login_required
def borrar_informe(grupo_id, mes):
    grupo = Grupo.query.get_or_404(grupo_id)
    anio = 2025 if mes in ['septiembre', 'octubre', 'noviembre', 'diciembre'] else 2026

    informe = InformeFaltas.query.filter_by(grupo_id=grupo.id, mes=mes, anio=anio).first()

    if not informe:
        flash("No hay informe para este grupo y mes", "warning")
        return redirect(url_for("main.ver_absentismo_mes", mes=mes))

    InformeAlumno.query.filter_by(informe_id=informe.id).delete()
    db.session.delete(informe)
    db.session.commit()

    flash("Informe eliminado correctamente", "success")
    return redirect(url_for("main.ver_absentismo_mes", mes=mes))

@main_bp.route('/descargar-informe-horizontal/<int:grupo_id>')
@login_required
def descargar_informe_horizontal(grupo_id):
    from openpyxl import Workbook
    from openpyxl.styles import PatternFill, Font
    from io import BytesIO

    grupo = Grupo.query.get_or_404(grupo_id)

    # Determinar el curso académico actual (puedes ajustar esto)
    mes_actual = datetime.now().strftime('%B').lower()
    anio_actual = datetime.now().year
    anio_inicio = calcular_anio_academico(mes_actual)
    anio_academico = f"{anio_inicio}-{anio_inicio + 1}"

    # Buscar todos los informes de ese grupo en ese curso académico
    informes = InformeFaltas.query.filter_by(grupo_id=grupo_id, anio=anio_inicio).all()

    if not informes:
        flash("No hay informes para este grupo en este curso.", "warning")
        return redirect(url_for("main.ver_absentismo_mes", mes=mes_actual))

    # Crear hoja Excel
    wb = Workbook()
    ws = wb.active
    ws.title = f"{grupo.nombre} {anio_academico}"

    # Cabecera dinámica
    cabecera = ["Alumno"]
    meses_ordenados = ["septiembre", "octubre", "noviembre", "diciembre", "enero", "febrero", "marzo", "abril", "mayo", "junio"]
    informes_ordenados = sorted(informes, key=lambda i: meses_ordenados.index(i.mes))

    for inf in informes_ordenados:
        cabecera += [f"CJ {inf.mes[:3]}", f"CI {inf.mes[:3]}", f"% {inf.mes[:3]}"]

    ws.append(cabecera)

    # Estilos por niveles de absentismo
    fill_amarillo = PatternFill(start_color="FFFACD", end_color="FFFACD", fill_type="solid")  # 10%-25%
    fill_rojo = PatternFill(start_color="FFC7CE", end_color="FFC7CE", fill_type="solid")  # >25%

    # Alumnos
    todos_alumnos = Alumno.query.filter_by(grupo_id=grupo_id).order_by(Alumno.apellidos).all()

    for alumno in todos_alumnos:
        fila = [f"{alumno.apellidos.upper()}, {alumno.nombre}"]

        for inf in informes_ordenados:
            entrada = next((e for e in inf.alumnos if e.alumno_id == alumno.id), None)
            if entrada:
                fila += [
                    entrada.faltas_justificadas,
                    entrada.faltas_injustificadas,
                    round(entrada.porcentaje_injustificadas, 1)
                ]
            else:
                fila += ["", "", ""]

        ws.append(fila)

        # Pintar de amarillo si algún mes fue absentista
        row = ws.max_row
        for i, inf in enumerate(informes_ordenados):
            entrada = next((e for e in inf.alumnos if e.alumno_id == alumno.id), None)
            if entrada and entrada.absentista:
                color = fill_rojo if entrada.porcentaje_injustificadas > 25 else fill_amarillo
                for col in range(2 + i * 3, 5 + i * 3):  # columnas CJ, CI, %
                    ws.cell(row=row, column=col).fill = color

    # Ajustar ancho
    for col in ws.columns:
        max_len = max(len(str(cell.value)) for cell in col if cell.value)
        ws.column_dimensions[col[0].column_letter].width = max_len + 2

    # Descargar
    output = BytesIO()
    wb.save(output)
    output.seek(0)

    filename = f"informe_acumulado_{grupo.nombre.replace(' ', '_')}_{anio_academico}.xlsx"
    return send_file(
        output,
        download_name=filename,
        as_attachment=True,
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )

@main_bp.route('/absentismo/resumen')
@login_required
def resumen_absentismo():
    # Determinar año académico actual
    mes_actual = datetime.now().strftime("%B").lower()
    anio_inicio = calcular_anio_academico(mes_actual)
    anio_academico = f"{anio_inicio}-{anio_inicio + 1}"

    # Obtener todos los grupos
    grupos = Grupo.query.order_by(Grupo.nombre).all()

    resumen_grupos = []

    for grupo in grupos:
        informes = InformeFaltas.query.filter_by(grupo_id=grupo.id, anio=anio_inicio).all()
        total_alumnos = Alumno.query.filter_by(grupo_id=grupo.id).count()
        total_informes = len(informes)

        total_absentistas = 0
        total_porcentajes = 0
        total_entradas = 0

        for inf in informes:
            for entrada in inf.alumnos:
                total_porcentajes += entrada.porcentaje_injustificadas
                total_entradas += 1
                if entrada.absentista:
                    total_absentistas += 1

        resumen_grupos.append({
            "grupo": grupo,
            "num_meses": total_informes,
            "num_alumnos": total_alumnos,
            "num_absentistas": total_absentistas,
            "media_porcentaje": round(total_porcentajes / total_entradas, 1) if total_entradas else 0
        })

    return render_template("absentismo/resumen.html",
                           anio_academico=anio_academico,
                           resumen_grupos=resumen_grupos)