"""API que usa el ERP (SPEC-fase3 PC1 a PC1i, PC16 a PC21). Todo responde JSON y exige la clave PORTAL_ERP_TOKEN."""

import hmac
import json
import mimetypes
import os
import uuid
from functools import wraps

from django import forms
from django.conf import settings
from django.db import IntegrityError, transaction
from django.http import Http404, JsonResponse
from django.urls import path
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from accounts.models import Rol, Usuario
from . import correos, historial, storage
from .encargados import obtener_o_invitar
from .forms import EmpresaForm, ModificacionForm, ProyectoForm, encargados_formset
from .models import Accion, Archivo, Empresa, EstadoArchivo, Modificacion, Proyecto
from .permisos import vivos
from .subidas import EXTENSIONES_PERMITIDAS

EMAIL_ERP = 'sistema-erp@empresabkb.cl'
MAX_HITOS = 20  # PC1i


def usuario_erp():
    """Usuario técnico «ERP BKB»: lo crea la primera vez que se necesita. Inactivo: no entra ni aparece en las listas."""
    usuario, creado = Usuario.objects.get_or_create(
        email=EMAIL_ERP, defaults={'nombre': 'ERP BKB', 'rol': Rol.PERSONAL, 'is_active': False})
    if creado:
        usuario.set_unusable_password()
        usuario.save()
    return usuario


def con_clave_erp(vista):  # PC19
    @csrf_exempt
    @wraps(vista)
    def envoltura(request, *args, **kwargs):
        if not settings.PORTAL_ERP_TOKEN:
            raise Http404  # el acceso no existe
        if not (request.is_secure() or settings.DEBUG):
            return JsonResponse({'error': 'Se exige HTTPS.'}, status=403)
        enviada = request.headers.get('Authorization', '').removeprefix('Bearer ').strip()
        if not hmac.compare_digest(enviada.encode(), settings.PORTAL_ERP_TOKEN.encode()):
            return JsonResponse({'error': 'Clave no válida.'}, status=401)
        return vista(request, *args, **kwargs)
    return envoltura


def _json(request):
    try:
        datos = json.loads(request.body or b'{}')
    except ValueError:
        return None
    return datos if isinstance(datos, dict) else None


def _errores(errores):
    return JsonResponse({'errores': errores}, status=400)  # PC1b


def _de_form(form, prefijo=''):
    return {f'{prefijo}{campo}': [str(e) for e in lista] for campo, lista in form.errors.items()}


def _base(request):
    return request.build_absolute_uri('/').rstrip('/')


def _norm_rut(rut):
    rut = rut.replace('.', '').replace(' ', '').replace('-', '').upper()
    return f'{rut[:-1]}-{rut[-1]}' if len(rut) > 1 else rut


def _proyecto_json(p):
    return {'id': str(p.pk), 'nombre': p.nombre, 'estado': p.estado, 'codigo_erp': p.codigo_erp}


@con_clave_erp  # antes que el método: sin clave configurada todo es 404
@require_GET
def empresas(request):  # PC1d, PC1h
    rut, q = request.GET.get('rut', '').strip(), request.GET.get('q', '').strip()
    if rut:
        # El RUT se guarda como lo escribieron (con o sin puntos): se compara normalizado
        buscado = _norm_rut(rut)
        encontradas = [e for e in Empresa.objects.exclude(rut='') if _norm_rut(e.rut) == buscado]
    elif q:
        encontradas = list(Empresa.objects.filter(nombre__icontains=q))
    else:
        return _errores({'rut': ['Indica rut o q.']})
    return JsonResponse({'empresas': [{
        'id': str(e.pk), 'nombre': e.nombre, 'rut': e.rut,
        'encargados': [{'nombre': u.nombre, 'email': u.email} for u in e.encargados.all()],
        'proyectos': [_proyecto_json(p) for p in vivos().filter(empresa=e, codigo_erp__isnull=True)],
    } for e in encontradas]})


@con_clave_erp  # antes que el método: sin clave configurada todo es 404
@require_GET
def personal(request):  # E3
    usuarios = ProyectoForm().fields['encargados_bkb'].queryset
    return JsonResponse({'personal': [{'id': str(u.pk), 'nombre': u.nombre, 'email': u.email} for u in usuarios]})


def _validar_hitos(datos):
    """PC1i: devuelve (nombres, revision, errores)."""
    nombres, revision = datos.get('hitos'), str(datos.get('revision_nombre') or 'Revisión').strip()
    if not isinstance(nombres, list) or not all(isinstance(n, str) for n in nombres):
        return None, None, {'hitos': ['Envía la lista de nombres de los hitos.']}
    nombres = [n.strip() for n in nombres]
    if not 1 <= len(nombres) <= MAX_HITOS:
        return None, None, {'hitos': [f'Debe haber entre 1 y {MAX_HITOS} hitos.']}
    todos = [*nombres, revision]
    if not all(todos) or any(len(n) > 200 for n in todos):
        return None, None, {'hitos': ['Los nombres no pueden estar vacíos ni pasar de 200 caracteres.']}
    if len({n.casefold() for n in todos}) != len(todos):
        return None, None, {'hitos': ['Los nombres de los hitos no se pueden repetir.']}
    return nombres, revision, {}


@con_clave_erp  # antes que el método: sin clave configurada todo es 404
@require_POST
def crear_proyecto(request):  # PC1, PC1b, PC1c
    datos = _json(request)
    if datos is None:
        return _errores({'__all__': ['El cuerpo debe ser un objeto JSON.']})
    codigo = str(datos.get('codigo_erp') or '').strip() or None
    if codigo and (previo := Proyecto.objects.filter(codigo_erp=codigo).first()):  # PC1c: el mismo, no uno nuevo
        return JsonResponse({'proyecto': _proyecto_json(previo), 'creado': False})

    nueva = datos.get('empresa_nueva')
    errores = {}
    form_empresa = EmpresaForm({'nombre': nueva.get('nombre', ''), 'rut': nueva.get('rut', '')}) \
        if isinstance(nueva, dict) else None
    form = ProyectoForm({
        'empresa': datos.get('empresa'), 'nombre': datos.get('nombre', ''), 'estado': 'activo',
        'fecha_inicio': datos.get('fecha_inicio'), 'fecha_termino': datos.get('fecha_termino'),
        'encargados_bkb': datos.get('encargados_bkb') or []})
    if form_empresa:
        form.fields['empresa'].required = False  # se crea más abajo
    pares = [(e.get('nombre', ''), e.get('email', '')) for e in datos.get('encargados') or [] if isinstance(e, dict)]
    post = {'encargados-TOTAL_FORMS': len(pares), 'encargados-INITIAL_FORMS': 0,
            'encargados-MIN_NUM_FORMS': 0, 'encargados-MAX_NUM_FORMS': 1000}
    for n, (nombre, email) in enumerate(pares):
        post[f'encargados-{n}-nombre'], post[f'encargados-{n}-email'] = nombre, email
    encargados = encargados_formset(post, None, obligatorio=True)  # E2
    nombres, revision, err_hitos = _validar_hitos(datos)

    if form_empresa is not None and not form_empresa.is_valid():
        errores.update(_de_form(form_empresa, 'empresa_nueva.'))
    if not form.is_valid():
        errores.update(_de_form(form))
    if not encargados.is_valid():
        errores['encargados'] = [str(e) for e in encargados.non_form_errors()]
        for n, f in enumerate(encargados.forms):
            errores.update(_de_form(f, f'encargados-{n}-'))
        if not errores['encargados']:
            del errores['encargados']
    errores.update(err_hitos)
    if errores:
        return _errores(errores)

    usuarios = [obtener_o_invitar(request, nombre, email)[0] for nombre, email in encargados.encargados]  # E4, E5
    with transaction.atomic():
        proyecto = form.save(commit=False)
        if form_empresa:
            proyecto.empresa = form_empresa.save()
        proyecto.codigo_erp = codigo
        try:
            with transaction.atomic():
                proyecto.save()
        except IntegrityError:  # PC1c: otro pedido igual ganó la carrera
            transaction.set_rollback(True)  # sin esto se guardaría la empresa nueva
            return JsonResponse({'proyecto': _proyecto_json(Proyecto.objects.get(codigo_erp=codigo)), 'creado': False})
        form.save_m2m()
        proyecto.encargados.set(usuarios)
        proyecto.crear_hitos_estandar(nombres, revision)  # PC1i
        historial.registrar(usuario_erp(), Accion.ERP_PROYECTO_CREADO, proyecto, proyecto, f'codigo_erp: {codigo or "-"}')
    correos.avisar_inicio(request, proyecto)  # V2, V6: después del atomic
    return JsonResponse({'proyecto': _proyecto_json(proyecto), 'creado': True}, status=201)


@con_clave_erp  # antes que el método: sin clave configurada todo es 404
@require_GET
def ver_proyecto(request, pk):  # PC10: a quién le llegará el correo antes de enviar
    proyecto = vivos().filter(pk=pk).first()
    if not proyecto:
        raise Http404
    return JsonResponse({**_proyecto_json(proyecto), 'destinatarios': proyecto.correos_encargados()})


@con_clave_erp  # antes que el método: sin clave configurada todo es 404
@require_POST
def ligar_proyecto(request, pk):  # PC1e: codigo_erp vacío = desligar
    proyecto = vivos().filter(pk=pk).first()
    if not proyecto:
        raise Http404
    datos = _json(request)
    if datos is None:
        return _errores({'__all__': ['El cuerpo debe ser un objeto JSON.']})
    codigo = str(datos.get('codigo_erp') or '').strip() or None
    if codigo and len(codigo) > 100:
        return _errores({'codigo_erp': ['Máximo 100 caracteres.']})
    if codigo and Proyecto.objects.filter(codigo_erp=codigo).exclude(pk=pk).exists():
        return JsonResponse({'errores': {'codigo_erp': ['Ese código ya está ligado a otro proyecto.']}}, status=409)
    anterior, proyecto.codigo_erp = proyecto.codigo_erp, codigo
    proyecto.save(update_fields=['codigo_erp'])
    if codigo:
        historial.registrar(usuario_erp(), Accion.ERP_PROYECTO_LIGADO, proyecto, proyecto, f'codigo_erp: {codigo}')
    elif anterior:
        historial.registrar(usuario_erp(), Accion.ERP_PROYECTO_DESLIGADO, proyecto, proyecto, f'codigo_erp: {anterior}')
    return JsonResponse({'proyecto': _proyecto_json(proyecto)})


@con_clave_erp  # antes que el método: sin clave configurada todo es 404
@require_POST
def datos_proyecto(request, pk):  # PC1f: solo nombre y término; no toca encargados ni inicio
    proyecto = vivos().filter(pk=pk).first()
    if not proyecto:
        raise Http404
    datos = _json(request)
    if datos is None:
        return _errores({'__all__': ['El cuerpo debe ser un objeto JSON.']})
    form = ProyectoForm({
        'empresa': proyecto.empresa_id, 'nombre': datos.get('nombre', proyecto.nombre), 'estado': proyecto.estado,
        'fecha_inicio': proyecto.fecha_inicio, 'fecha_termino': datos.get('fecha_termino', proyecto.fecha_termino),
    }, instance=proyecto)
    form.fields.pop('encargados_bkb')  # no se toca la lista de encargados BKB
    if not form.is_valid():  # A3
        return _errores(_de_form(form))
    Proyecto.objects.filter(pk=pk).update(nombre=form.cleaned_data['nombre'], fecha_termino=form.cleaned_data['fecha_termino'])
    proyecto.refresh_from_db()
    return JsonResponse({'proyecto': _proyecto_json(proyecto)})


def _modificacion_json(m, creada=None):
    datos = {'id': str(m.pk), 'origen_erp': m.origen_erp, 'enviada_en': m.enviada_en,
             'correos_enviados': m.correos_enviados,
             'destinatarios': m.proyecto.correos_encargados()}
    if creada is not None:
        datos['creada'] = creada
    return datos


@con_clave_erp  # antes que el método: sin clave configurada todo es 404
@require_POST
def crear_modificacion(request):  # PC17, PC18
    origen = request.POST.get('origen_erp', '').strip()
    if not origen:
        return _errores({'origen_erp': ['Es obligatorio.']})
    if previa := Modificacion.objects.filter(origen_erp=origen).select_related('proyecto').first():  # no se duplica
        return JsonResponse(_modificacion_json(previa, creada=False))
    try:
        proyecto = vivos().get(pk=request.POST.get('proyecto', ''))
    except (Proyecto.DoesNotExist, ValueError, forms.ValidationError):
        return _errores({'proyecto': ['Proyecto no encontrado.']})
    form = ModificacionForm(request.POST)
    errores = _de_form(form) if not form.is_valid() else {}
    nombre = request.POST.get('creada_por_nombre', '').strip()
    if not nombre or len(nombre) > 200:
        errores['creada_por_nombre'] = ['Indica quién la envía (hasta 200 caracteres).']
    limite = settings.MAX_UPLOAD_MB * 1024 * 1024
    for f in request.FILES.getlist('archivos'):
        if os.path.splitext(f.name.lower())[1] not in EXTENSIONES_PERMITIDAS or not 0 < f.size <= limite:
            errores.setdefault('archivos', []).append(f'{f.name}: tipo no permitido, vacío o sobre {settings.MAX_UPLOAD_MB} MB.')
    if errores:
        return _errores(errores)

    erp = usuario_erp()
    subidos = []  # Archivos ya subidos al Space, aún sin guardar en la base
    try:
        for f in request.FILES.getlist('archivos'):
            tipo = f.content_type or mimetypes.guess_type(f.name)[0] or 'application/octet-stream'
            a = Archivo(pk=uuid.uuid4(), proyecto=proyecto, nombre_original=f.name[:255], tamano=f.size, tipo=tipo[:100],
                        subido_por=erp, estado=EstadoArchivo.DISPONIBLE)
            a.clave_space = storage.clave_para(proyecto, a)
            storage.guardar(a.clave_space, f.read(), tipo)
            subidos.append(a)
    except Exception:  # ponytail: las ya subidas quedan huérfanas en el Space (claves UUID sin registro); el portal nunca borra del Space (docs/04)
        return JsonResponse({'error': 'No se pudo subir un archivo al almacenamiento.'}, status=502)

    try:
        with transaction.atomic():
            m = Modificacion.objects.create(
                proyecto=proyecto, titulo=form.cleaned_data['titulo'], descripcion=form.cleaned_data['descripcion'],
                creada_por=erp, origen_erp=origen, creada_por_nombre=nombre)
            for a in subidos:
                a.modificacion = m
                a.save()
    except IntegrityError:  # otro pedido con el mismo origen_erp ganó la carrera (sus subidas quedan huérfanas, como arriba)
        return JsonResponse(_modificacion_json(Modificacion.objects.get(origen_erp=origen), creada=False))

    ahora = timezone.now()  # M1, M6: igual que enviar_modificacion
    Modificacion.objects.filter(pk=m.pk, enviada_en__isnull=True).update(
        enviada_en=ahora, correos_enviados=1, ultimo_correo_en=ahora)
    m.refresh_from_db()
    enviado = correos.avisar_modificacion(m, _base(request))
    if enviado:
        correos.avisar_modificacion_enviada(m, _base(request))
    return JsonResponse({**_modificacion_json(m, creada=True), 'correo_enviado': enviado}, status=201)


@con_clave_erp  # antes que el método: sin clave configurada todo es 404
@require_GET
def estado_modificacion(request, pk):  # PC1g, PC1h
    m = Modificacion.objects.select_related('proyecto', 'respondida_por').filter(pk=pk).first()
    if not m:
        raise Http404
    quien = m.respondida_por
    return JsonResponse({
        'id': str(m.pk), 'estado': m.estado, 'enviada_en': m.enviada_en,
        'respondida_por': (quien.nombre or quien.email) if quien else None, 'respondida_en': m.respondida_en,
        'motivo_rechazo': m.motivo_rechazo, 'correos_enviados': m.correos_enviados,
        'proyecto_eliminado': m.proyecto.eliminado_en is not None})


urlpatterns = [
    path('empresas/', empresas, name='empresas'),
    path('personal/', personal, name='personal'),
    path('proyectos/', crear_proyecto, name='crear_proyecto'),
    path('proyectos/<uuid:pk>/', ver_proyecto, name='ver_proyecto'),
    path('proyectos/<uuid:pk>/ligar/', ligar_proyecto, name='ligar_proyecto'),
    path('proyectos/<uuid:pk>/datos/', datos_proyecto, name='datos_proyecto'),
    path('modificaciones/', crear_modificacion, name='crear_modificacion'),
    path('modificaciones/<uuid:pk>/', estado_modificacion, name='estado_modificacion'),
]
