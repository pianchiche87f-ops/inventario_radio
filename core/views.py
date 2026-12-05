import csv
from datetime import timedelta
from uuid import UUID

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Count, OuterRef, Q, Subquery
from django.http import HttpResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_date

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill

from inventario.forms import RadioForm, ConstatacionForm
from inventario.models import Radio, MovimientoKardex
from inventario.qr import generar_qr_radio

from .forms import OrdenTrabajoForm, MantenimientoForm, SalidaTercerosForm
from .models import OrdenTrabajo, Mantenimiento, SalidaTerceros

# ---------------------------------------------------------------------------
# Constantes y funciones auxiliares
# ---------------------------------------------------------------------------

CAMPOS_BUSQUEDA_LISTA = ("codigo_interno", "marca", "numero_serie")
CAMPOS_BUSQUEDA_ORDEN = ("codigo_interno", "numero_serie", "marca", "modelo")

ESTADOS_SIN_MANTENIMIENTO = (
    Radio.Estado.BAJA,
    Radio.Estado.EN_TERCEROS,
    Radio.Estado.MANTENIMIENTO,
)


def _parse_fecha(texto):
    """Convierte 'AAAA-MM-DD' en fecha. Devuelve None si está vacío o es inválido."""
    if not texto:
        return None
    try:
        return parse_date(texto)
    except ValueError:
        return None


def _buscar_radios(buscar, campos):
    """Lista de radios ordenada, filtrada por el texto en los campos indicados."""
    radios = Radio.objects.all().order_by("codigo_interno")

    if buscar:
        filtro = Q()
        for campo in campos:
            filtro |= Q(**{f"{campo}__icontains": buscar})
        radios = radios.filter(filtro)

    return radios


def _radio_tiene_orden_activa(radio):
    return OrdenTrabajo.objects.filter(
        radio=radio,
        estado=OrdenTrabajo.ESTADO_INICIADA,
    ).exists()


def _estilizar_encabezado(hoja, fila):
    """Aplica el estilo (negrita, texto blanco, fondo azul) a una fila de Excel."""
    for celda in hoja[fila]:
        celda.font = Font(bold=True, color="FFFFFF")
        celda.fill = PatternFill(
            start_color="1F4E78",
            end_color="1F4E78",
            fill_type="solid",
        )


def _ajustar_columnas(hoja, anchos):
    for letra, ancho in anchos.items():
        hoja.column_dimensions[letra].width = ancho


def _respuesta_excel(nombre_archivo):
    respuesta = HttpResponse(
        content_type=(
            "application/vnd.openxmlformats-officedocument." "spreadsheetml.sheet"
        )
    )
    respuesta["Content-Disposition"] = f'attachment; filename="{nombre_archivo}"'
    return respuesta


def _consultar_trazabilidad(busqueda, tipo, fecha_desde, fecha_hasta):
    """
    Lógica única de búsqueda y filtros de trazabilidad.
    La usan la pantalla y las exportaciones CSV/Excel.
    Devuelve (radio, movimientos, error).
    """
    vacio = MovimientoKardex.objects.none()

    if not busqueda:
        return None, vacio, None

    radio = Radio.objects.filter(
        Q(codigo_interno__iexact=busqueda) | Q(numero_serie__iexact=busqueda)
    ).first()

    if radio is None:
        return (
            None,
            vacio,
            (
                f"No se encontró ningún radio con el código "
                f"o número de serie {busqueda}."
            ),
        )

    inicio = _parse_fecha(fecha_desde)
    fin = _parse_fecha(fecha_hasta)

    if fecha_desde and inicio is None:
        return radio, vacio, "La fecha inicial no es válida."

    if fecha_hasta and fin is None:
        return radio, vacio, "La fecha final no es válida."

    if inicio and fin and inicio > fin:
        return (
            radio,
            vacio,
            ("La fecha inicial no puede ser posterior a la fecha final."),
        )

    movimientos = radio.movimientos_kardex.select_related("registrado_por").order_by(
        "-fecha"
    )

    if tipo and tipo in dict(MovimientoKardex.Tipo.choices):
        movimientos = movimientos.filter(tipo=tipo)

    if inicio:
        movimientos = movimientos.filter(fecha__date__gte=inicio)

    if fin:
        movimientos = movimientos.filter(fecha__date__lte=fin)

    return radio, movimientos, None


@login_required(login_url="login")
def dashboard(request):
    # Una sola consulta agrupada en lugar de seis conteos separados.
    conteos = dict(
        Radio.objects.order_by().values_list("estado").annotate(cantidad=Count("pk"))
    )

    total_radios = sum(conteos.values())
    radios_disponibles = conteos.get(Radio.Estado.DISPONIBLE, 0)
    radios_asignados = conteos.get(Radio.Estado.ASIGNADO, 0)
    radios_mantenimiento = conteos.get(Radio.Estado.MANTENIMIENTO, 0)
    radios_en_terceros = conteos.get(Radio.Estado.EN_TERCEROS, 0)
    radios_dados_de_baja = conteos.get(Radio.Estado.BAJA, 0)
    print("CONTEOS:", conteos)
    print("ESTADO BAJA:", Radio.Estado.BAJA)
    print("TOTAL BAJAS:", radios_dados_de_baja)

    # Datos para el gráfico circular del inventario.
    estado_inventario = [
        {
            "nombre": "Operativos",
            "cantidad": radios_disponibles,
            "color": "#006400",
        },
        {
            "nombre": "Asignados",
            "cantidad": radios_asignados,
            "color": "#4A70E2",
        },
        {
            "nombre": "En mantenimiento",
            "cantidad": radios_mantenimiento,
            "color": "#D4AF37",
        },
        {
            "nombre": "En terceros",
            "cantidad": radios_en_terceros,
            "color": "#7d59c2",
        },
        {
            "nombre": "Baja",
            "cantidad": radios_dados_de_baja,
            "color": "#dc3545",
        },
    ]

    # Últimos movimientos registrados.
    ultimos_movimientos = MovimientoKardex.objects.select_related(
        "radio", "registrado_por"
    ).order_by("-fecha")[:5]

    # Últimas constataciones físicas registradas.
    ultimas_constataciones = (
        MovimientoKardex.objects.filter(tipo=MovimientoKardex.Tipo.CONSTATACION)
        .select_related("radio", "registrado_por")
        .order_by("-fecha")[:5]
    )

    # Equipos que están bajo custodia de terceros.
    equipos_en_terceros = Radio.objects.filter(
        estado=Radio.Estado.EN_TERCEROS
    ).order_by("codigo_interno")

    # Total de equipos pendientes de devolución.
    total_retornos_pendientes = radios_en_terceros

    # Radios en terceros cuya fecha prevista de devolución ya venció.
    equipos_retorno_vencido = Radio.objects.filter(
        estado=Radio.Estado.EN_TERCEROS,
        fecha_devolucion_prevista__lt=timezone.localdate(),
    ).order_by("fecha_devolucion_prevista")

    # Equipos actualmente en mantenimiento.
    equipos_mantenimiento = Radio.objects.filter(
        estado=Radio.Estado.MANTENIMIENTO
    ).order_by("codigo_interno")

    contexto = {
        "total_radios": total_radios,
        "radios_disponibles": radios_disponibles,
        "radios_asignados": radios_asignados,
        "radios_mantenimiento": radios_mantenimiento,
        "radios_en_terceros": radios_en_terceros,
        "radios_dados_de_baja": radios_dados_de_baja,
        "estado_inventario": estado_inventario,
        "ultimos_movimientos": ultimos_movimientos,
        "equipos_en_terceros": equipos_en_terceros,
        "total_retornos_pendientes": total_retornos_pendientes,
        "equipos_mantenimiento": equipos_mantenimiento,
        "ultimas_constataciones": ultimas_constataciones,
        "equipos_retorno_vencido": equipos_retorno_vencido,
    }

    return render(request, "core/dashboard.html", contexto)


@login_required(login_url="login")
def exportar_inventario_excel(request):

    radios = Radio.objects.all().order_by("codigo_interno")

    libro = Workbook()
    hoja = libro.active
    hoja.title = "Inventario de radios"

    hoja.append(["INVENTARIO GENERAL DE RADIOS"])
    hoja.append(["Total de equipos registrados", radios.count()])
    hoja.append(
        ["Fecha de generación", timezone.localtime().strftime("%d/%m/%Y %H:%M")]
    )
    hoja.append([])

    encabezados = [
        "Código interno",
        "Número de serie",
        "Marca",
        "Modelo",
        "Estado",
        "Ubicación",
        "Responsable",
        "Fecha de registro",
    ]

    hoja.append(encabezados)

    _estilizar_encabezado(hoja, 5)

    for radio in radios:
        hoja.append(
            [
                radio.codigo_interno or "",
                radio.numero_serie or "",
                radio.marca or "",
                radio.modelo or "",
                radio.get_estado_display(),
                radio.ubicacion or "",
                radio.responsable or "",
                (
                    timezone.localtime(radio.fecha_registro).strftime("%d/%m/%Y %H:%M")
                    if radio.fecha_registro
                    else ""
                ),
            ]
        )

    anchos = {
        "A": 20,
        "B": 22,
        "C": 20,
        "D": 20,
        "E": 22,
        "F": 28,
        "G": 28,
        "H": 25,
    }

    _ajustar_columnas(hoja, anchos)

    hoja.freeze_panes = "A6"
    hoja.auto_filter.ref = f"A5:H{hoja.max_row}"

    respuesta = _respuesta_excel("inventario_general_radios.xlsx")

    libro.save(respuesta)

    return respuesta


@login_required(login_url="login")
def lista_radios(request):
    buscar = request.GET.get("buscar", "").strip()
    radios = _buscar_radios(buscar, CAMPOS_BUSQUEDA_LISTA)

    return render(
        request,
        "core/lista_radios.html",
        {
            "radios": radios,
            "buscar": buscar,
            "total_radios": Radio.objects.count(),
        },
    )


@login_required(login_url="login")
def registrar_radio(request):
    if request.method == "POST":
        formulario = RadioForm(request.POST)

        if formulario.is_valid():
            radio = formulario.save()

            if not radio.imagen_qr:
                radio.imagen_qr = generar_qr_radio(radio, request)
                radio.save(update_fields=["imagen_qr"])

            messages.success(request, "Radio registrado correctamente.")

            return redirect("lista_radios")

    else:
        formulario = RadioForm()

    return render(
        request,
        "core/registrar_radio.html",
        {
            "formulario": formulario,
        },
    )


@login_required(login_url="login")
def ingresar_constatacion(request):
    error = None

    if request.method == "POST":
        identificador = request.POST.get("identificador", "").strip()

        if not identificador:
            error = "Ingresa el código interno o escanea el QR."

        else:
            # Primero buscar por código interno.
            radio = Radio.objects.filter(codigo_interno__iexact=identificador).first()

            # Si no existe, intentar identificarlo mediante UUID.
            if radio is None:
                identificador_qr = identificador.rstrip("/").split("/")[-1]

                try:
                    uuid_validado = UUID(identificador_qr)

                    radio = Radio.objects.filter(identificador_qr=uuid_validado).first()

                except ValueError:
                    radio = None

            # Si se encontró el equipo, abrir el formulario.
            if radio:
                return redirect(
                    "registrar_constatacion",
                    identificador_qr=radio.identificador_qr,
                )

            # Si no existe, mostrar mensaje.
            error = (
                "Equipo no registrado. Verifica el código interno "
                "o el código QR e inténtalo nuevamente."
            )

    return render(
        request,
        "core/ingresar_constatacion.html",
        {
            "error": error,
        },
    )


@login_required(login_url="login")
def detalle_radio(request, identificador_qr):
    radio = get_object_or_404(
        Radio,
        identificador_qr=identificador_qr,
    )

    movimientos = radio.movimientos_kardex.select_related("registrado_por")

    return render(
        request,
        "core/detalle_radio.html",
        {
            "radio": radio,
            "movimientos": movimientos,
        },
    )


@login_required(login_url="login")
def generador_qr(request):
    radio = None
    error = None

    if request.method == "POST":
        codigo_interno = request.POST.get("codigo_interno", "").strip()

        if not codigo_interno:
            error = "Introduce el código interno del radio."
        else:
            try:
                radio = Radio.objects.get(codigo_interno__iexact=codigo_interno)

                if not radio.imagen_qr:
                    imagen_qr = generar_qr_radio(
                        radio,
                        request,
                    )

                    radio.imagen_qr.save(
                        imagen_qr.name,
                        imagen_qr,
                        save=True,
                    )

            except Radio.DoesNotExist:
                error = (
                    f"No se encontró ningún radio con el " f"código {codigo_interno}."
                )

    return render(
        request,
        "core/generador_qr.html",
        {
            "radio": radio,
            "error": error,
        },
    )


@login_required(login_url="login")
def trazabilidad(request):
    busqueda = request.GET.get("buscar", "").strip()
    tipo = request.GET.get("tipo", "").strip()
    fecha_desde = request.GET.get("fecha_desde", "").strip()
    fecha_hasta = request.GET.get("fecha_hasta", "").strip()

    radio, movimientos, error = _consultar_trazabilidad(
        busqueda, tipo, fecha_desde, fecha_hasta
    )

    contexto = {
        "codigo": busqueda,
        "busqueda": busqueda,
        "radio": radio,
        "movimientos": movimientos,
        "error": error,
        "tipo_seleccionado": tipo,
        "tipos_movimiento": MovimientoKardex.Tipo.choices,
        "fecha_desde": fecha_desde,
        "fecha_hasta": fecha_hasta,
    }

    return render(request, "core/trazabilidad.html", contexto)


@login_required(login_url="login")
def registrar_constatacion(request, identificador_qr):
    radio = get_object_or_404(
        Radio,
        identificador_qr=identificador_qr,
    )

    if request.method == "POST":
        formulario = ConstatacionForm(request.POST)

        if formulario.is_valid():
            ubicacion = formulario.cleaned_data["ubicacion"]
            responsable = formulario.cleaned_data["responsable"]
            condicion_fisica = formulario.cleaned_data["condicion_fisica"]
            descripcion = formulario.cleaned_data["descripcion"]

            # Evitar que se registre dos veces la misma constatación
            # del mismo equipo dentro de un intervalo de 30 segundos.
            fecha_limite = timezone.now() - timedelta(seconds=30)

            duplicado = MovimientoKardex.objects.filter(
                radio=radio,
                tipo=MovimientoKardex.Tipo.CONSTATACION,
                ubicacion=ubicacion,
                responsable=responsable,
                condicion_fisica=condicion_fisica,
                descripcion=(descripcion or "Constatación física del equipo."),
                registrado_por=request.user,
                fecha__gte=fecha_limite,
            ).exists()

            if duplicado:
                messages.warning(
                    request,
                    "Esta constatación ya fue registrada recientemente. "
                    "No se creó un registro duplicado.",
                )
                return redirect("lista_constataciones")

            with transaction.atomic():
                radio.ubicacion = ubicacion
                radio.responsable = responsable

                radio.save(update_fields=["ubicacion", "responsable"])

                MovimientoKardex.objects.create(
                    radio=radio,
                    tipo=MovimientoKardex.Tipo.CONSTATACION,
                    descripcion=(descripcion or "Constatación física del equipo."),
                    ubicacion=ubicacion,
                    responsable=responsable,
                    condicion_fisica=condicion_fisica,
                    registrado_por=request.user,
                )

            messages.success(request, "Constatación física registrada correctamente.")

            return redirect("lista_constataciones")

    else:
        formulario = ConstatacionForm(
            initial={
                "ubicacion": radio.ubicacion,
                "responsable": radio.responsable,
            }
        )

    return render(
        request,
        "core/registrar_constatacion.html",
        {
            "radio": radio,
            "formulario": formulario,
        },
    )


@login_required(login_url="login")
def lista_constataciones(request):

    # Obtener las constataciones registradas.
    constataciones = MovimientoKardex.objects.filter(
        tipo=MovimientoKardex.Tipo.CONSTATACION
    ).select_related("radio", "registrado_por")

    codigo = request.GET.get("codigo", "").strip()
    desde = request.GET.get("desde", "").strip()
    hasta = request.GET.get("hasta", "").strip()

    # Aplicar filtros.
    if codigo:
        constataciones = constataciones.filter(radio__codigo_interno__icontains=codigo)

    fecha_inicio = _parse_fecha(desde)
    fecha_fin = _parse_fecha(hasta)

    if desde and fecha_inicio is None:
        messages.warning(request, "La fecha inicial no es válida y se ignoró.")

    if hasta and fecha_fin is None:
        messages.warning(request, "La fecha final no es válida y se ignoró.")

    if fecha_inicio:
        constataciones = constataciones.filter(fecha__date__gte=fecha_inicio)

    if fecha_fin:
        constataciones = constataciones.filter(fecha__date__lte=fecha_fin)

    # Obtener únicamente la última constatación de cada radio.
    ultima_por_equipo = constataciones.filter(radio_id=OuterRef("radio_id")).order_by(
        "-fecha", "-id"
    )

    constataciones = constataciones.filter(
        pk__in=Subquery(ultima_por_equipo.values("pk")[:1])
    ).order_by("-fecha", "-id")

    # Resumen general del inventario.
    total_equipos = Radio.objects.count()

    # Contar cada radio una sola vez.
    equipos_constatados = (
        MovimientoKardex.objects.filter(tipo=MovimientoKardex.Tipo.CONSTATACION)
        .values("radio_id")
        .distinct()
        .count()
    )

    equipos_pendientes = max(total_equipos - equipos_constatados, 0)

    porcentaje_avance = (
        round((equipos_constatados / total_equipos) * 100, 1)
        if total_equipos > 0
        else 0
    )

    return render(
        request,
        "core/lista_constataciones.html",
        {
            "constataciones": constataciones,
            "codigo": codigo,
            "fecha_desde": desde,
            "fecha_hasta": hasta,
            "total_constataciones": constataciones.count(),
            "total_equipos": total_equipos,
            "equipos_constatados": equipos_constatados,
            "equipos_pendientes": equipos_pendientes,
            "porcentaje_avance": porcentaje_avance,
        },
    )


@login_required(login_url="login")
def seleccionar_radio_orden(request):
    buscar = request.GET.get("buscar", "").strip()
    radios = _buscar_radios(buscar, CAMPOS_BUSQUEDA_ORDEN)

    contexto = {
        "radios": radios,
        "buscar": buscar,
    }

    return render(
        request,
        "core/seleccionar_radio_orden.html",
        contexto,
    )


@login_required(login_url="login")
def iniciar_orden(request, identificador_qr):
    radio = get_object_or_404(
        Radio,
        identificador_qr=identificador_qr,
    )

    # Evitar que un radio tenga dos órdenes abiertas.
    if _radio_tiene_orden_activa(radio):
        messages.warning(
            request,
            f"El radio {radio.codigo_interno} ya tiene una orden de trabajo en proceso. "
            "Debe cerrarse antes de iniciar otra.",
        )
        return redirect("lista_ordenes")

    if request.method != "POST":
        formulario = OrdenTrabajoForm(
            initial={
                "radio": radio,
                "responsable": radio.responsable,
                "fecha_inicio": timezone.localtime().strftime("%Y-%m-%dT%H:%M"),
            }
        )

        return render(
            request,
            "core/orden_trabajo.html",
            {
                "radio": radio,
                "formulario": formulario,
            },
        )

    formulario = OrdenTrabajoForm(request.POST)

    if formulario.is_valid():
        radio_seleccionado = formulario.cleaned_data["radio"]

        if radio_seleccionado.pk != radio.pk:
            formulario.add_error(
                "radio",
                "El radio seleccionado no coincide con el equipo consultado.",
            )
        else:
            with transaction.atomic():
                # Bloquear el radio para que dos usuarios no puedan
                # crear dos órdenes activas al mismo tiempo.
                Radio.objects.select_for_update().get(pk=radio.pk)

                if _radio_tiene_orden_activa(radio):
                    messages.warning(
                        request,
                        "Este radio ya tiene una orden de trabajo en proceso.",
                    )
                    return redirect("lista_ordenes")

                orden = formulario.save(commit=False)
                orden.radio = radio
                orden.codigo_radio = radio.codigo_interno
                orden.estado = OrdenTrabajo.ESTADO_INICIADA
                orden.fecha_terminado = None
                orden.save()

                MovimientoKardex.objects.create(
                    radio=radio,
                    tipo=MovimientoKardex.Tipo.ORDEN_INICIADA,
                    descripcion=(
                        f"Orden iniciada: {orden.descripcion}. "
                        f"Fecha límite: "
                        f"{timezone.localtime(orden.fecha_limite):%d/%m/%Y %H:%M}."
                    ),
                    ubicacion=radio.ubicacion,
                    responsable=orden.responsable,
                    registrado_por=request.user,
                )

            messages.success(
                request,
                "La orden de trabajo se registró correctamente.",
            )

            return redirect("lista_ordenes")

    return render(
        request,
        "core/orden_trabajo.html",
        {
            "radio": radio,
            "formulario": formulario,
        },
    )


@login_required(login_url="login")
def cerrar_orden(request, orden_id):
    if request.method != "POST":
        return redirect("trazabilidad")

    orden = get_object_or_404(
        OrdenTrabajo.objects.select_related("radio"),
        pk=orden_id,
    )

    if orden.estado == OrdenTrabajo.ESTADO_CERRADA:
        messages.info(
            request,
            "Esta orden ya está cerrada.",
        )
    else:
        with transaction.atomic():
            orden.estado = OrdenTrabajo.ESTADO_CERRADA
            orden.fecha_terminado = timezone.now()
            orden.save(update_fields=["estado", "fecha_terminado"])

            radio = orden.radio

            if radio is not None:
                MovimientoKardex.objects.create(
                    radio=radio,
                    tipo=MovimientoKardex.Tipo.ORDEN_CERRADA,
                    descripcion=(
                        f"Orden cerrada: {orden.descripcion}. "
                        f"Fecha real de terminación: "
                        f"{timezone.localtime(orden.fecha_terminado):%d/%m/%Y %H:%M}."
                    ),
                    ubicacion=radio.ubicacion,
                    responsable=orden.responsable,
                    registrado_por=request.user,
                )

        messages.success(
            request,
            "La orden se cerró correctamente.",
        )

    if orden.radio is not None:
        return redirect(f"/trazabilidad/?codigo={orden.radio.codigo_interno}")

    return redirect("trazabilidad")


@login_required(login_url="login")
def lista_ordenes(request):
    ahora = timezone.now()

    ordenes = OrdenTrabajo.objects.select_related("radio").order_by("-fecha_inicio")

    # Indicadores del módulo.
    total_ordenes = ordenes.count()

    ordenes_en_proceso = ordenes.filter(estado=OrdenTrabajo.ESTADO_INICIADA).count()

    ordenes_finalizadas = ordenes.filter(estado=OrdenTrabajo.ESTADO_CERRADA).count()

    ordenes_vencidas = ordenes.filter(
        estado=OrdenTrabajo.ESTADO_INICIADA,
        fecha_limite__lt=ahora,
    ).count()

    contexto = {
        "ordenes": ordenes,
        "total_ordenes": total_ordenes,
        "ordenes_en_proceso": ordenes_en_proceso,
        "ordenes_finalizadas": ordenes_finalizadas,
        "ordenes_vencidas": ordenes_vencidas,
    }

    return render(
        request,
        "core/lista_ordenes.html",
        contexto,
    )


@login_required(login_url="login")
def mantenimiento(request):
    if request.method == "POST":
        form = MantenimientoForm(request.POST)

        if form.is_valid():
            radio = form.cleaned_data["radio"]

            with transaction.atomic():
                # Bloquear el radio y comprobar su estado actual.
                # No se permite mantenimiento a equipos dados de baja,
                # en poder de terceros o ya en mantenimiento.
                radio = Radio.objects.select_for_update().get(pk=radio.pk)

                if radio.estado in ESTADOS_SIN_MANTENIMIENTO:
                    messages.error(
                        request,
                        "No se puede registrar el mantenimiento: "
                        "el estado actual del equipo no lo permite.",
                    )
                    return redirect("mantenimiento")

                # Guardar el estado que tenía el radio antes
                # de entrar en mantenimiento.
                nuevo_mantenimiento = form.save(commit=False)
                nuevo_mantenimiento.estado_radio_anterior = radio.estado
                nuevo_mantenimiento.estado = Mantenimiento.EN_PROCESO
                nuevo_mantenimiento.save()

                # Cambiar el estado del equipo en el inventario.
                radio.estado = Radio.Estado.MANTENIMIENTO
                radio.save(update_fields=["estado"])

                # Registrar el movimiento en el Kardex.
                MovimientoKardex.objects.create(
                    radio=radio,
                    tipo=MovimientoKardex.Tipo.MANTENIMIENTO,
                    descripcion=(
                        f"Inicio de mantenimiento "
                        f"{nuevo_mantenimiento.get_tipo_intervencion_display()}. "
                        f"{nuevo_mantenimiento.descripcion}"
                    ),
                    ubicacion=radio.ubicacion,
                    responsable=radio.responsable or request.user.username,
                    registrado_por=request.user,
                )

            messages.success(
                request,
                f"El mantenimiento del equipo "
                f"{radio.codigo_interno} se registró correctamente. "
                f"El equipo ahora está en mantenimiento.",
            )
            return redirect("mantenimiento")

    else:
        form = MantenimientoForm()

    mantenimientos = Mantenimiento.objects.select_related("radio").order_by(
        "-fecha_registro"
    )

    mantenimientos_activos = (
        mantenimientos.exclude(estado=Mantenimiento.FINALIZADO)
        .filter(anulado=False)
        .count()
    )

    mantenimientos_vencidos = sum(1 for item in mantenimientos if item.vencido)

    contexto = {
        "form": form,
        "mantenimientos": mantenimientos,
        "mantenimientos_activos": mantenimientos_activos,
        "mantenimientos_vencidos": mantenimientos_vencidos,
    }

    return render(request, "core/mantenimiento.html", contexto)


@login_required(login_url="login")
def finalizar_mantenimiento(request, mantenimiento_id):
    mantenimiento = get_object_or_404(
        Mantenimiento.objects.select_related("radio"),
        id=mantenimiento_id,
        anulado=False,
    )

    if request.method != "POST":
        return redirect("mantenimiento")

    if mantenimiento.estado != Mantenimiento.EN_PROCESO:
        messages.error(request, "Este mantenimiento no se encuentra en proceso.")
        return redirect("mantenimiento")

    trabajo = request.POST.get("trabajo_realizado", "").strip()

    if not trabajo:
        messages.error(
            request, "Debes describir el trabajo realizado antes de finalizar."
        )
        return redirect("mantenimiento")

    radio = mantenimiento.radio

    # Evitar finalizar sin conocer el estado anterior del equipo.
    if not mantenimiento.estado_radio_anterior:
        messages.error(
            request,
            "No se puede restaurar el estado del equipo porque "
            "no se registró su estado anterior. "
            "Debes revisarlo antes de finalizar.",
        )
        return redirect("mantenimiento")

    with transaction.atomic():

        # Finalizar el mantenimiento.
        mantenimiento.estado = Mantenimiento.FINALIZADO
        mantenimiento.fecha_finalizacion = timezone.now()
        mantenimiento.trabajo_realizado = trabajo
        mantenimiento.finalizado_por = request.user
        mantenimiento.resultado = "OPERATIVO"
        mantenimiento.save()

        # Restaurar el estado que tenía el radio anteriormente.
        if radio.estado == Radio.Estado.MANTENIMIENTO:
            radio.estado = mantenimiento.estado_radio_anterior
            radio.save(update_fields=["estado"])

        # Seleccionar el tipo de movimiento para el Kardex.
        if mantenimiento.tipo_intervencion == Mantenimiento.CORRECTIVO:
            tipo_movimiento = MovimientoKardex.Tipo.REPARACION
        else:
            tipo_movimiento = MovimientoKardex.Tipo.MANTENIMIENTO

        # Registrar la finalización en el Kardex.
        MovimientoKardex.objects.create(
            radio=radio,
            tipo=tipo_movimiento,
            descripcion=(
                f"Finalización de "
                f"{mantenimiento.get_tipo_intervencion_display()}. "
                f"Trabajo realizado: {trabajo}"
            ),
            ubicacion=radio.ubicacion,
            responsable=radio.responsable or request.user.username,
            registrado_por=request.user,
        )

    messages.success(
        request,
        f"El mantenimiento del equipo {radio.codigo_interno} "
        f"se finalizó correctamente. Se restauró su estado anterior.",
    )

    return redirect("mantenimiento")


@login_required(login_url="login")
def anular_mantenimiento(request, mantenimiento_id):
    mantenimiento = get_object_or_404(
        Mantenimiento.objects.select_related("radio"),
        id=mantenimiento_id,
        anulado=False,
    )

    if request.method != "POST":
        return redirect("mantenimiento")

    if mantenimiento.estado != Mantenimiento.EN_PROCESO:
        messages.error(
            request, "Solo se pueden anular mantenimientos que estén en proceso."
        )
        return redirect("mantenimiento")

    motivo = request.POST.get("motivo_anulacion", "").strip()

    if not motivo:
        messages.error(request, "Debes indicar el motivo de la anulación.")
        return redirect("mantenimiento")

    radio = mantenimiento.radio

    if not mantenimiento.estado_radio_anterior:
        messages.error(
            request,
            "No se puede anular porque no se registró el estado anterior "
            "del equipo. Debes revisarlo antes de continuar.",
        )
        return redirect("mantenimiento")

    with transaction.atomic():

        # Registrar la anulación.
        mantenimiento.anulado = True
        mantenimiento.motivo_anulacion = motivo
        mantenimiento.fecha_anulacion = timezone.now()
        mantenimiento.anulado_por = request.user
        mantenimiento.save()

        # Restaurar el estado anterior del radio.
        if radio.estado == Radio.Estado.MANTENIMIENTO:
            radio.estado = mantenimiento.estado_radio_anterior
            radio.save(update_fields=["estado"])

        # Registrar la anulación en el Kardex.
        MovimientoKardex.objects.create(
            radio=radio,
            tipo=MovimientoKardex.Tipo.MANTENIMIENTO,
            descripcion=(f"Mantenimiento anulado. " f"Motivo: {motivo}"),
            ubicacion=radio.ubicacion,
            responsable=radio.responsable or request.user.username,
            registrado_por=request.user,
        )

    messages.success(
        request,
        f"El mantenimiento del equipo {radio.codigo_interno} "
        f"fue anulado correctamente. Se restauró su estado anterior.",
    )

    return redirect("mantenimiento")


@login_required(login_url="login")
def registrar_salida_terceros(request):

    if request.method == "POST":
        formulario = SalidaTercerosForm(request.POST)

        if formulario.is_valid():
            radio_seleccionado = formulario.cleaned_data["radio"]

            with transaction.atomic():

                # Bloquear el registro mientras se procesa la salida.
                radio = Radio.objects.select_for_update().get(pk=radio_seleccionado.pk)

                # Verificar nuevamente la disponibilidad.
                if radio.estado != Radio.Estado.DISPONIBLE:
                    messages.error(
                        request, "Este radio ya no está disponible para entregarlo."
                    )
                    return redirect("registrar_salida_terceros")

                # Crear el registro de salida.
                salida = formulario.save(commit=False)
                salida.radio = radio
                salida.registrado_por = request.user
                salida.estado = SalidaTerceros.Estado.PENDIENTE
                salida.save()

                # Actualizar el estado del equipo.
                radio.estado = Radio.Estado.EN_TERCEROS
                radio.fecha_devolucion_prevista = salida.fecha_devolucion_prevista
                radio.save(
                    update_fields=[
                        "estado",
                        "fecha_devolucion_prevista",
                    ]
                )

                # Registrar el movimiento en el Kardex.
                MovimientoKardex.objects.create(
                    radio=radio,
                    tipo=MovimientoKardex.Tipo.ASIGNACION,
                    descripcion=(
                        f"Salida a terceros. "
                        f"Receptor: {salida.receptor}. "
                        f"Motivo: {salida.motivo}. "
                        f"Devolución prevista: "
                        f"{salida.fecha_devolucion_prevista:%d/%m/%Y}."
                    ),
                    ubicacion="En poder de terceros",
                    responsable=salida.receptor,
                    registrado_por=request.user,
                )

            messages.success(
                request,
                f"La salida del radio {radio.codigo_interno} "
                "se registró correctamente.",
            )

            return redirect("lista_salidas_terceros")

    else:
        formulario = SalidaTercerosForm()

    return render(
        request,
        "core/registrar_salida_terceros.html",
        {
            "formulario": formulario,
        },
    )


@login_required(login_url="login")
def lista_salidas_terceros(request):

    hoy = timezone.localdate()

    salidas = SalidaTerceros.objects.select_related("radio", "registrado_por")

    salidas_pendientes = salidas.filter(estado=SalidaTerceros.Estado.PENDIENTE)

    salidas_vencidas = salidas_pendientes.filter(fecha_devolucion_prevista__lt=hoy)

    salidas_proximas = salidas_pendientes.filter(
        fecha_devolucion_prevista__gte=hoy,
        fecha_devolucion_prevista__lte=hoy + timedelta(days=7),
    )

    contexto = {
        "salidas": salidas,
        "total_salidas": salidas.count(),
        "salidas_pendientes": salidas_pendientes.count(),
        "salidas_vencidas": salidas_vencidas.count(),
        "salidas_proximas": salidas_proximas.count(),
        "hoy": hoy,
    }

    return render(
        request,
        "core/lista_salidas_terceros.html",
        contexto,
    )


@login_required(login_url="login")
def devolver_salida_terceros(request, salida_id):

    if request.method != "POST":
        return redirect("lista_salidas_terceros")

    with transaction.atomic():

        salida = get_object_or_404(
            SalidaTerceros.objects.select_for_update(),
            pk=salida_id,
        )

        if salida.estado != SalidaTerceros.Estado.PENDIENTE:
            messages.error(request, "Esta salida ya fue devuelta o anulada.")
            return redirect("lista_salidas_terceros")

        radio = Radio.objects.select_for_update().get(pk=salida.radio_id)

        # Registrar la devolución.
        salida.estado = SalidaTerceros.Estado.DEVUELTO
        salida.fecha_devolucion_real = timezone.now()
        salida.devuelto_por = request.user
        salida.save(
            update_fields=[
                "estado",
                "fecha_devolucion_real",
                "devuelto_por",
            ]
        )

        # Restaurar la disponibilidad del radio.
        radio.estado = Radio.Estado.DISPONIBLE
        radio.fecha_devolucion_prevista = None
        radio.save(
            update_fields=[
                "estado",
                "fecha_devolucion_prevista",
            ]
        )

        # Registrar la devolución en el Kardex.
        MovimientoKardex.objects.create(
            radio=radio,
            tipo=MovimientoKardex.Tipo.DEVOLUCION,
            descripcion=(
                f"Devolución de terceros. "
                f"Receptor: {salida.receptor}. "
                f"Fecha de devolución: "
                f"{salida.fecha_devolucion_real:%d/%m/%Y %H:%M}."
            ),
            ubicacion="Inventario",
            responsable=salida.receptor,
            registrado_por=request.user,
        )

    messages.success(
        request, f"El radio {radio.codigo_interno} fue devuelto correctamente."
    )

    return redirect("lista_salidas_terceros")


def obtener_datos_trazabilidad_exportacion(request):
    busqueda = request.GET.get("buscar", "").strip()
    tipo = request.GET.get("tipo", "").strip()
    fecha_desde = request.GET.get("fecha_desde", "").strip()
    fecha_hasta = request.GET.get("fecha_hasta", "").strip()

    if not busqueda:
        messages.error(request, "Primero debes buscar un radio.")
        return None, None

    radio, movimientos, error = _consultar_trazabilidad(
        busqueda, tipo, fecha_desde, fecha_hasta
    )

    if error:
        messages.error(request, error)
        return None, None

    return radio, movimientos


@login_required(login_url="login")
def exportar_trazabilidad_csv(request):
    radio, movimientos = obtener_datos_trazabilidad_exportacion(request)

    if radio is None:
        return redirect("trazabilidad")

    respuesta = HttpResponse(content_type="text/csv; charset=utf-8-sig")
    respuesta["Content-Disposition"] = (
        f'attachment; filename="trazabilidad_{radio.codigo_interno}.csv"'
    )

    respuesta.write("\ufeff")
    escritor = csv.writer(respuesta, delimiter=";")

    escritor.writerow(["TRAZABILIDAD DE RADIOS"])
    escritor.writerow(["Código interno", radio.codigo_interno])
    escritor.writerow(["Número de serie", radio.numero_serie or "—"])
    escritor.writerow(["Marca", radio.marca])
    escritor.writerow(["Modelo", radio.modelo])
    escritor.writerow([])

    escritor.writerow(
        [
            "Fecha y hora",
            "Evento",
            "Descripción",
            "Ubicación",
            "Responsable",
            "Condición física",
            "Registrado por",
        ]
    )

    for movimiento in movimientos:
        escritor.writerow(
            [
                movimiento.fecha.strftime("%d/%m/%Y %H:%M"),
                movimiento.get_tipo_display(),
                movimiento.descripcion,
                movimiento.ubicacion or "—",
                movimiento.responsable or "—",
                movimiento.get_condicion_fisica_display() or "—",
                movimiento.registrado_por or "—",
            ]
        )

    return respuesta


@login_required(login_url="login")
def exportar_trazabilidad_excel(request):
    radio, movimientos = obtener_datos_trazabilidad_exportacion(request)

    if radio is None:
        return redirect("trazabilidad")

    libro = Workbook()
    hoja = libro.active
    hoja.title = "Trazabilidad"

    hoja.append(["TRAZABILIDAD DE RADIOS"])
    hoja.append(["Código interno", radio.codigo_interno])
    hoja.append(["Número de serie", radio.numero_serie or "—"])
    hoja.append(["Marca", radio.marca])
    hoja.append(["Modelo", radio.modelo])
    hoja.append([])

    encabezados = [
        "Fecha y hora",
        "Evento",
        "Descripción",
        "Ubicación",
        "Responsable",
        "Condición física",
        "Registrado por",
    ]

    hoja.append(encabezados)

    _estilizar_encabezado(hoja, 7)

    for movimiento in movimientos:
        hoja.append(
            [
                movimiento.fecha.strftime("%d/%m/%Y %H:%M"),
                movimiento.get_tipo_display(),
                movimiento.descripcion,
                movimiento.ubicacion or "—",
                movimiento.responsable or "—",
                movimiento.get_condicion_fisica_display() or "—",
                str(movimiento.registrado_por or "—"),
            ]
        )

    anchos = {
        "A": 20,
        "B": 24,
        "C": 45,
        "D": 25,
        "E": 25,
        "F": 30,
        "G": 25,
    }

    _ajustar_columnas(hoja, anchos)

    hoja.freeze_panes = "A8"
    hoja.auto_filter.ref = f"A7:G{hoja.max_row}"

    respuesta = _respuesta_excel(f"trazabilidad_{radio.codigo_interno}.xlsx")

    libro.save(respuesta)

    return respuesta