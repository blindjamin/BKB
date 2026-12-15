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
from django.shortcuts import get_object_or_404
from django.urls import path
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from accounts.models import Rol, Usuario
from . import carpetas as carp
from . import correos, historial, storage
from .encargados import obtener_o_invitar
from .forms import EmpresaForm, HitoFormSet, ModificacionForm, ProyectoForm, encargados_formset
from .models import Accion, Archivo, Carpeta, DescargaLog, Empresa, EstadoArchivo, Modificacion, Proyecto
from .modificaciones import marcar_enviada
from .permisos import vivos
from .subidas import EXTENSIONES_PERMITIDAS
from .views import _get_client_ip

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


def _form_encargados(datos, instancia=None):
    """El formset de encargados cliente a partir de `encargados: [{nombre, email}]` (E2: al menos uno)."""
    pares = [(e.get('nombre', ''), e.get('email', '')) for e in datos.get('encargados') or [] if isinstance(e, dict)]
    post = {'encargados-TOTAL_FORMS': len(pares), 'encargados-INITIAL_FORMS': 0,
            'encargados-MIN_NUM_FORMS': 0, 'encargados-MAX_NUM_FORMS': 1000}
    for n, (nombre, email) in enumerate(pares):
        post[f'encargados-{n}-nombre'], post[f'encargados-{n}-email'] = nombre, email
    return encargados_formset(post, instancia, obligatorio=True)


def _errores_encargados(encargados):
    errores = {}
    if not encargados.is_valid():
        if lista := [str(e) for e in encargados.non_form_errors()]:
            errores['encargados'] = lista
        for n, f in enumerate(encargados.forms):
            errores.update(_de_form(f, f'encargados-{n}-'))
    return errores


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
    encargados = _form_encargados(datos)  # E2
    nombres, revision, err_hitos = _validar_hitos(datos)

    if form_empresa is not None and not form_empresa.is_valid():
        errores.update(_de_form(form_empresa, 'empresa_nueva.'))
    if not form.is_valid():
        errores.update(_de_form(form))
    errores.update(_errores_encargados(encargados))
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


def _vivo(pk):
    proyecto = vivos().filter(pk=pk).first()
    if not proyecto:
        raise Http404
    return proyecto


def _quien(u):
    return (u.nombre or u.email) if u else None


def _proyecto_completo(p):  # PB1 a PB4: todo lo que el ERP muestra del proyecto
    hitos = list(p.hitos.select_related('cumplido_por'))
    revision = next((h for h in hitos if h.es_revision and h.cumplido), None)
    return {
        **_proyecto_json(p), 'destinatarios': p.correos_encargados(),
        'fecha_inicio': p.fecha_inicio, 'fecha_termino': p.fecha_termino, 'finalizado_en': p.finalizado_en,
        'encargados': [{'nombre': u.nombre, 'email': u.email} for u in p.encargados.all()],
        'encargados_bkb': [str(u.pk) for u in p.encargados_bkb.all()],
        'hitos': [{'id': str(h.pk), 'nombre': h.nombre, 'orden': h.orden, 'es_revision': h.es_revision,
                   'cumplido_en': h.cumplido_en, 'cumplido_por': _quien(h.cumplido_por)} for h in hitos],
        'rechazos_revision': [{'fecha': r.fecha, 'usuario': _quien(r.usuario), 'motivo': r.motivo}
                              for r in p.rechazos_revision.select_related('usuario')],
        'revision': {'aceptada_en': revision.cumplido_en if revision else None,
                     'aceptada_por': _quien(revision.cumplido_por) if revision else None},
    }


@con_clave_erp  # antes que el método: sin clave configurada todo es 404
@require_GET
def ver_proyecto(request, pk):  # PC10: a quién le llegará el correo antes de enviar
    return JsonResponse(_proyecto_completo(_vivo(pk)))


def _conflicto(mensaje):
    return JsonResponse({'errores': {'__all__': [mensaje]}}, status=409)


@con_clave_erp  # antes que el método: sin clave configurada todo es 404
@require_POST
def avanzar_hito(request, pk):  # PB1
    proyecto = _vivo(pk)
    datos = _json(request)
    if datos is None:
        return _errores({'__all__': ['El cuerpo debe ser un objeto JSON.']})
    hito = proyecto.marcar_siguiente_hito(usuario_erp())
    if not hito:
        return _conflicto('No quedan hitos por marcar: la Revisión la responde el cliente.')
    if datos.get('avisar'):
        correos.avisar_hitos(request, proyecto, destinatarios=proyecto.correos_encargados(), hito=hito)
    return JsonResponse(_proyecto_completo(proyecto))


@con_clave_erp  # antes que el método: sin clave configurada todo es 404
@require_POST
def retroceder_hito(request, pk):  # PB1
    proyecto = _vivo(pk)
    finalizado, hito = proyecto.deshacer_ultimo_hito()
    if finalizado:  # A6
        return _conflicto('El proyecto está finalizado: los hitos no se pueden deshacer.')
    if not hito:
        return _conflicto('No hay hitos cumplidos que deshacer.')
    return JsonResponse(_proyecto_completo(proyecto))


@con_clave_erp  # antes que el método: sin clave configurada todo es 404
@require_POST
def editar_hitos(request, pk):  # PB4: la lista final de hitos que no son la Revisión
    proyecto = _vivo(pk)
    datos = _json(request)
    if datos is None:
        return _errores({'__all__': ['El cuerpo debe ser un objeto JSON.']})
    if proyecto.finalizado:
        return _conflicto('El proyecto está finalizado; sus hitos no se pueden cambiar.')
    lista = datos.get('hitos')
    if not isinstance(lista, list) or not all(isinstance(h, dict) for h in lista):
        return _errores({'hitos': ['Envía la lista de hitos como [{id?, nombre}].']})
    revision = proyecto.hitos.filter(es_revision=True).first()
    nombres, revision_nombre, err = _validar_hitos(
        {'hitos': [h.get('nombre') for h in lista],
         'revision_nombre': datos.get('revision_nombre') or (revision.nombre if revision else 'Revisión')})
    if err:
        return _errores(err)
    existentes = list(proyecto.hitos.filter(es_revision=False))  # mismo orden que el queryset del formset
    posicion = {str(h.get('id')): n for n, h in enumerate(lista, 1) if h.get('id')}
    if len(posicion) != sum(1 for h in lista if h.get('id')) or not set(posicion) <= {str(h.pk) for h in existentes}:
        return _errores({'hitos': ['Algún id no es un hito de este proyecto (o está repetido).']})
    nuevos = [n for n, h in enumerate(lista, 1) if not h.get('id')]
    post = {'hitos-TOTAL_FORMS': len(existentes) + len(nuevos), 'hitos-INITIAL_FORMS': len(existentes),
            'hitos-MIN_NUM_FORMS': 0, 'hitos-MAX_NUM_FORMS': 1000}
    for i, h in enumerate(existentes):  # los que no vienen se quitan (A2: el formset lo rechaza si están cumplidos)
        pos = posicion.get(str(h.pk))
        post[f'hitos-{i}-id'] = str(h.pk)
        post[f'hitos-{i}-nombre'] = nombres[pos - 1] if pos else h.nombre
        post[f'hitos-{i}-posicion'] = pos or ''
        if not pos:
            post[f'hitos-{i}-DELETE'] = 'on'
    for j, pos in enumerate(nuevos, len(existentes)):
        post[f'hitos-{j}-nombre'], post[f'hitos-{j}-posicion'] = nombres[pos - 1], pos
    formset = HitoFormSet(post, instance=proyecto, queryset=proyecto.hitos.filter(es_revision=False))
    if not formset.is_valid():  # A2, A4
        mensajes = [str(e) for e in formset.non_form_errors()]
        for f in formset.forms:
            mensajes += [str(e) for lista_ in f.errors.values() for e in lista_]
        return _errores({'hitos': mensajes or ['Hitos no válidos.']})
    proyecto.guardar_hitos(formset, revision_nombre)
    return JsonResponse(_proyecto_completo(proyecto))


@con_clave_erp  # antes que el método: sin clave configurada todo es 404
@require_POST
def editar_encargados(request, pk):  # PB3: encargados del cliente, encargados BKB y fecha de inicio
    proyecto = _vivo(pk)
    datos = _json(request)
    if datos is None:
        return _errores({'__all__': ['El cuerpo debe ser un objeto JSON.']})
    form = ProyectoForm({
        'empresa': proyecto.empresa_id, 'nombre': proyecto.nombre, 'estado': proyecto.estado,
        'fecha_inicio': datos.get('fecha_inicio', proyecto.fecha_inicio), 'fecha_termino': proyecto.fecha_termino,
        'encargados_bkb': datos.get('encargados_bkb', [str(u.pk) for u in proyecto.encargados_bkb.all()])},
        instance=proyecto)
    encargados = _form_encargados(datos, proyecto)  # E2
    errores = _de_form(form) if not form.is_valid() else {}  # A3, E3
    errores.update(_errores_encargados(encargados))  # E5
    if errores:
        return _errores(errores)
    usuarios = [obtener_o_invitar(request, nombre, email)[0] for nombre, email in encargados.encargados]  # E4
    with transaction.atomic():
        form.save()
        proyecto.encargados.set(usuarios)
    return JsonResponse(_proyecto_completo(proyecto))


# ---- Archivos del proyecto (PB5) ----

def _archivo_json(a):
    return {'id': str(a.pk), 'nombre': a.nombre_original, 'tamano': a.tamano, 'tipo': a.tipo,
            'carpeta': str(a.carpeta_id) if a.carpeta_id else None, 'subido_en': a.subido_en}


def _carpeta_json(c):
    return {'id': str(c.pk), 'nombre': c.nombre, 'padre': str(c.padre_id) if c.padre_id else None}


def _papelera(proyecto):
    """Lo eliminado sin repetir lo que se fue dentro de una carpeta (eso vuelve con ella)."""
    junto_a = lambda x, c: c is not None and c.eliminado_en == x.eliminado_en  # noqa: E731
    carpetas = list(proyecto.carpetas.filter(eliminado_en__isnull=False).select_related('padre'))
    archivos = proyecto.archivos.filter(eliminado_en__isnull=False, estado=EstadoArchivo.DISPONIBLE,
                                        modificacion__isnull=True).select_related('carpeta')
    return {'carpetas': [{**_carpeta_json(c), 'eliminado_en': c.eliminado_en} for c in carpetas if not junto_a(c, c.padre)],
            'archivos': [{**_archivo_json(a), 'eliminado_en': a.eliminado_en} for a in archivos if not junto_a(a, a.carpeta)]}


def _subir(proyecto, archivos, carpeta=None, modificacion=None):
    """D1: guarda en el Space y crea los Archivo DISPONIBLES. Devuelve (lista, respuesta de error)."""
    if not archivos:
        return None, _errores({'archivos': ['Adjunta al menos un archivo.']})
    limite = settings.MAX_UPLOAD_MB * 1024 * 1024
    errores = [f'{f.name}: tipo no permitido, vacío o sobre {settings.MAX_UPLOAD_MB} MB.' for f in archivos
               if os.path.splitext(f.name.lower())[1] not in EXTENSIONES_PERMITIDAS or not 0 < f.size <= limite]
    if errores:
        return None, _errores({'archivos': errores})
    erp, subidos = usuario_erp(), []  # Archivos ya subidos al Space, aún sin guardar en la base
    try:
        for f in archivos:
            tipo = f.content_type or mimetypes.guess_type(f.name)[0] or 'application/octet-stream'
            a = Archivo(pk=uuid.uuid4(), proyecto=proyecto, carpeta=carpeta, modificacion=modificacion,
                        nombre_original=f.name[:255], tamano=f.size, tipo=tipo[:100], subido_por=erp,
                        estado=EstadoArchivo.DISPONIBLE)
            a.clave_space = storage.clave_para(proyecto, a)
            storage.guardar(a.clave_space, f.read(), tipo)
            subidos.append(a)
    except Exception:  # ponytail: las ya subidas quedan huérfanas en el Space (claves UUID sin registro); el portal nunca borra del Space (docs/04)
        return None, JsonResponse({'error': 'No se pudo subir un archivo al almacenamiento.'}, status=502)
    with transaction.atomic():
        for a in subidos:
            a.save()
    return subidos, None


def _archivos_de(request):
    return request.FILES.getlist('archivos') + request.FILES.getlist('archivos[]')


@con_clave_erp  # antes que el método: sin clave configurada todo es 404
@require_http_methods(['GET', 'POST'])
def archivos_proyecto(request, pk):
    proyecto = _vivo(pk)
    if request.method == 'GET':
        return JsonResponse({
            'carpetas': [_carpeta_json(c) for c in proyecto.carpetas.filter(eliminado_en__isnull=True)],
            'archivos': [_archivo_json(a) for a in proyecto.archivos.filter(
                estado=EstadoArchivo.DISPONIBLE, eliminado_en__isnull=True, modificacion__isnull=True)],
            'papelera': _papelera(proyecto)})
    carpeta = None
    if request.POST.get('carpeta'):
        try:
            carpeta = proyecto.carpetas.get(pk=request.POST['carpeta'], eliminado_en__isnull=True)
        except (Carpeta.DoesNotExist, ValueError, forms.ValidationError):
            return _errores({'carpeta': ['Carpeta no encontrada.']})
    subidos, error = _subir(proyecto, _archivos_de(request), carpeta=carpeta)
    return error or JsonResponse({'archivos': [_archivo_json(a) for a in subidos]}, status=201)


@con_clave_erp  # antes que el método: sin clave configurada todo es 404
@require_POST
def crear_carpeta(request, pk):
    proyecto = _vivo(pk)
    datos = _json(request)
    if datos is None:
        return _errores({'__all__': ['El cuerpo debe ser un objeto JSON.']})
    arbol = carp.Arbol(proyecto)
    try:
        padre = arbol.get(datos.get('padre'))
        carpeta = carp.crear(proyecto, arbol, padre, datos.get('nombre'), usuario_erp())  # C1 a C3
    except Http404:
        return _errores({'padre': ['Carpeta no encontrada.']})
    except ValueError as e:
        return _errores({'nombre': [str(e)]})
    except IntegrityError:  # otra carpeta con ese nombre nació al mismo tiempo
        return _conflicto('Ya existe una carpeta con ese nombre aquí.')
    return JsonResponse({'carpeta': _carpeta_json(carpeta)}, status=201)


def _ids(datos, campo):
    ids = datos.get(campo) or []
    if not isinstance(ids, list):
        raise ValueError(f'«{campo}» debe ser una lista de ids.')
    try:
        return list(dict.fromkeys(uuid.UUID(str(x)) for x in ids))
    except ValueError:
        raise ValueError(f'«{campo}» tiene un id no válido.')


@con_clave_erp  # antes que el método: sin clave configurada todo es 404
@require_POST
def elementos(request, pk):  # PB5: renombrar, mover, Papelera y restaurar, con las reglas de carpetas.py
    proyecto = _vivo(pk)
    datos = _json(request)
    if datos is None:
        return _errores({'__all__': ['El cuerpo debe ser un objeto JSON.']})
    accion = datos.get('accion')
    try:
        if accion not in ('renombrar', 'mover', 'papelera', 'restaurar'):
            raise ValueError('«accion» debe ser renombrar, mover, papelera o restaurar.')
        aids, cids = _ids(datos, 'archivos'), _ids(datos, 'carpetas')
        if not aids and not cids:
            raise ValueError('Indica al menos un archivo o carpeta.')
        erp, ahora = usuario_erp(), timezone.now()
        with transaction.atomic():  # un error en cualquiera deshace todo
            if accion == 'restaurar':
                if (proyecto.archivos.filter(pk__in=aids, eliminado_en__isnull=False, modificacion__isnull=True).count() != len(aids)
                        or proyecto.carpetas.filter(pk__in=cids, eliminado_en__isnull=False).count() != len(cids)):
                    raise ValueError('Algún elemento no está en la Papelera de este proyecto.')
                n, _ = carp.restaurar(proyecto, erp, aids, cids)
            else:
                arbol = carp.Arbol(proyecto)
                archivos = list(proyecto.archivos.filter(pk__in=aids, estado=EstadoArchivo.DISPONIBLE,
                                                         eliminado_en__isnull=True, modificacion__isnull=True))
                if len(archivos) != len(aids) or any(c not in arbol.por_id for c in cids):
                    raise ValueError('Algún archivo o carpeta no existe en este proyecto.')
                n = len(aids) + len(cids)
                if accion == 'renombrar':
                    if n != 1:
                        raise ValueError('Renombra de a un elemento.')
                    nombre = str(datos.get('nombre') or '').strip()
                    if archivos:
                        extension = os.path.splitext(archivos[0].nombre_original)[1]
                        if extension and nombre.lower().endswith(extension.lower()):
                            nombre = nombre[:-len(extension)]  # la extensión no cambia (R2)
                        carp.renombrar_archivo_a(archivos[0], nombre)
                    else:
                        carp.renombrar(arbol.por_id[cids[0]], nombre)
                elif accion == 'mover':
                    try:
                        destino = arbol.get(datos.get('destino'))  # R6: solo de este proyecto
                    except Http404:
                        raise ValueError('Carpeta de destino no encontrada.')
                    proyecto.archivos.filter(pk__in=aids).update(carpeta=destino)
                    for cid in cids:
                        carp._mover(arbol, arbol.por_id[cid], destino)  # R3, C3, R1
                else:
                    carp.archivos_a_papelera(archivos, erp, proyecto, ahora)
                    for cid in cids:  # releída: una carpeta marcada puede haberse ido ya dentro de otra
                        carpeta = Carpeta.objects.filter(proyecto=proyecto, pk=cid, eliminado_en__isnull=True).first()
                        if carpeta:
                            carp._a_papelera(carpeta, erp, ahora)
    except ValueError as e:
        return _errores({'elementos': [str(e)]})
    return JsonResponse({'afectados': n})


@con_clave_erp  # antes que el método: sin clave configurada todo es 404
@require_GET
def descarga_archivo(request, pk):  # PB5: archivo del proyecto o adjunto, no los de la Papelera
    archivo = Archivo.objects.filter(pk=pk, proyecto__in=vivos(), estado=EstadoArchivo.DISPONIBLE,
                                     eliminado_en__isnull=True).first()
    if not archivo:
        raise Http404
    DescargaLog.objects.create(usuario=usuario_erp(), archivo=archivo, ip=_get_client_ip(request))
    return JsonResponse({'url': storage.url_descarga(archivo.clave_space, archivo.nombre_original)})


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


def _adjuntos_json(m):
    return [{'id': str(a.pk), 'nombre': a.nombre_original, 'tamano': a.tamano} for a in m.adjuntos_disponibles()]


def _modificacion_json(m, creada=None):
    datos = {'id': str(m.pk), 'origen_erp': m.origen_erp, 'enviada_en': m.enviada_en,
             'correos_enviados': m.correos_enviados, 'adjuntos': _adjuntos_json(m),
             'destinatarios': m.proyecto.correos_encargados()}
    if creada is not None:
        datos['creada'] = creada
    return datos


def _datos(request):
    """JSON o formulario (la API nació multipart)."""
    return _json(request) if request.content_type == 'application/json' else request.POST.dict()


def _modificacion(pk):
    m = Modificacion.objects.select_related('proyecto').filter(pk=pk, proyecto__in=vivos()).first()
    if not m:
        raise Http404
    return m


YA_ENVIADA = 'La modificación ya fue enviada.'


@con_clave_erp  # antes que el método: sin clave configurada todo es 404
@require_POST
def crear_modificacion(request):  # PC17, PB7, PB10: crea el BORRADOR; enviarlo es otro paso
    datos = _datos(request)
    if datos is None:
        return _errores({'__all__': ['El cuerpo debe ser un objeto JSON.']})
    origen = str(datos.get('origen_erp') or '').strip()
    if not origen:
        return _errores({'origen_erp': ['Es obligatorio.']})
    if previa := Modificacion.objects.filter(origen_erp=origen).select_related('proyecto').first():  # no se duplica
        return JsonResponse(_modificacion_json(previa, creada=False))
    try:
        proyecto = vivos().get(pk=datos.get('proyecto', ''))
    except (Proyecto.DoesNotExist, ValueError, forms.ValidationError):
        return _errores({'proyecto': ['Proyecto no encontrado.']})
    form = ModificacionForm(datos)
    errores = _de_form(form) if not form.is_valid() else {}
    nombre = str(datos.get('creada_por_nombre') or '').strip()
    if not nombre or len(nombre) > 200:
        errores['creada_por_nombre'] = ['Indica quién la envía (hasta 200 caracteres).']
    copia = None
    if datos.get('copiar_adjuntos_de'):  # PB10
        try:
            copia = proyecto.modificaciones.get(pk=datos['copiar_adjuntos_de'])
        except (Modificacion.DoesNotExist, ValueError, forms.ValidationError):
            errores['copiar_adjuntos_de'] = ['Modificación no encontrada en este proyecto.']
    if errores:
        return _errores(errores)

    erp = usuario_erp()
    try:
        with transaction.atomic():
            m = Modificacion.objects.create(
                proyecto=proyecto, titulo=form.cleaned_data['titulo'], descripcion=form.cleaned_data['descripcion'],
                creada_por=erp, origen_erp=origen, creada_por_nombre=nombre)
            for a in copia.adjuntos_disponibles() if copia else []:
                carp._copiar_archivo(a, None, a.nombre_original, erp, modificacion=m)
    except IntegrityError:  # otro pedido con el mismo origen_erp ganó la carrera
        return JsonResponse(_modificacion_json(Modificacion.objects.get(origen_erp=origen), creada=False))
    except Exception:  # ponytail: lo ya copiado en el Space queda huérfano (el portal nunca borra del Space)
        return JsonResponse({'error': 'No se pudo copiar un adjunto en el almacenamiento.'}, status=502)
    return JsonResponse(_modificacion_json(m, creada=True), status=201)


@con_clave_erp  # antes que el método: sin clave configurada todo es 404
@require_http_methods(['GET', 'POST'])
def modificacion(request, pk):  # GET: PC1g, PC1h, PB8 · POST: actualiza el borrador
    if request.method == 'POST':
        m, datos = _modificacion(pk), _json(request)
        if datos is None:
            return _errores({'__all__': ['El cuerpo debe ser un objeto JSON.']})
        form = ModificacionForm(datos)
        if not form.is_valid():
            return _errores(_de_form(form))
        # El UPDATE condicional evita pisar una modificación que se envió mientras se editaba
        if not Modificacion.objects.filter(pk=m.pk, enviada_en__isnull=True).update(
                titulo=form.cleaned_data['titulo'], descripcion=form.cleaned_data['descripcion']):
            return _conflicto(YA_ENVIADA)
        m.refresh_from_db()
        return JsonResponse(_modificacion_json(m))
    m = Modificacion.objects.select_related('proyecto', 'respondida_por').filter(pk=pk).first()
    if not m:
        raise Http404
    quien = m.respondida_por
    return JsonResponse({
        'id': str(m.pk), 'estado': m.estado, 'enviada_en': m.enviada_en,
        'respondida_por': (quien.nombre or quien.email) if quien else None, 'respondida_en': m.respondida_en,
        'motivo_rechazo': m.motivo_rechazo, 'correos_enviados': m.correos_enviados,
        'proyecto_eliminado': m.proyecto.eliminado_en is not None, 'adjuntos': _adjuntos_json(m)})


@con_clave_erp  # antes que el método: sin clave configurada todo es 404
@require_POST
def subir_adjuntos(request, pk):  # PB8
    m = _modificacion(pk)
    if m.enviada_en:
        return _conflicto(YA_ENVIADA)
    subidos, error = _subir(m.proyecto, _archivos_de(request), modificacion=m)
    return error or JsonResponse([{'id': str(a.pk), 'nombre': a.nombre_original, 'tamano': a.tamano} for a in subidos],
                                 status=201, safe=False)


@con_clave_erp  # antes que el método: sin clave configurada todo es 404
@require_POST
def quitar_adjunto(request, pk, aid):  # PB8: a la Papelera, como en el portal
    m = _modificacion(pk)
    if m.enviada_en:
        return _conflicto(YA_ENVIADA)
    adjunto = get_object_or_404(m.adjuntos_disponibles(), pk=aid)
    carp.archivos_a_papelera([adjunto], usuario_erp(), m.proyecto, timezone.now())
    return JsonResponse({'quitado': str(adjunto.pk)})


@con_clave_erp  # antes que el método: sin clave configurada todo es 404
@require_POST
def enviar_modificacion(request, pk):  # PB9: guarda el texto final y envía como enviar_modificacion (M1, M2, M6)
    m, datos = _modificacion(pk), _json(request)
    if datos is None:
        return _errores({'__all__': ['El cuerpo debe ser un objeto JSON.']})
    form = ModificacionForm(datos)
    errores = _de_form(form) if not form.is_valid() else {}
    nombre = str(datos.get('creada_por_nombre') or '').strip()
    if not nombre or len(nombre) > 200:
        errores['creada_por_nombre'] = ['Indica quién la envía (hasta 200 caracteres).']
    if errores:
        return _errores(errores)
    if not marcar_enviada(m, titulo=form.cleaned_data['titulo'], descripcion=form.cleaned_data['descripcion'],
                          creada_por_nombre=nombre):
        return _conflicto(YA_ENVIADA)
    enviado = correos.avisar_modificacion(m, _base(request))
    if enviado:
        correos.avisar_modificacion_enviada(m, _base(request))
    return JsonResponse({**_modificacion_json(m), 'correo_enviado': enviado})


@con_clave_erp  # antes que el método: sin clave configurada todo es 404
@require_POST
def eliminar_modificacion(request, pk):  # PB11
    m = _modificacion(pk)
    if m.enviada_en:
        return _conflicto(YA_ENVIADA)
    # Un borrador nunca lo vio el cliente. Sus adjuntos no pueden quedar en la Papelera del proyecto (se
    # restaurarían como archivos generales): se borran sus filas, con las descargas del ERP, y queda el historial.
    # ponytail: los objetos siguen en el Space (el portal nunca borra del Space)
    adjuntos = list(m.adjuntos.all())
    with transaction.atomic():
        if not Modificacion.objects.select_for_update().filter(pk=m.pk, enviada_en__isnull=True).exists():
            return _conflicto(YA_ENVIADA)
        historial.registrar(usuario_erp(), Accion.ARCHIVO_PAPELERA, adjuntos, m.proyecto,
                            f'adjunto del borrador «{m.titulo}», eliminado')
        DescargaLog.objects.filter(archivo__in=adjuntos).delete()
        m.adjuntos.all().delete()
        m.delete()
    return JsonResponse({'eliminada': str(pk)})


urlpatterns = [
    path('empresas/', empresas, name='empresas'),
    path('personal/', personal, name='personal'),
    path('proyectos/', crear_proyecto, name='crear_proyecto'),
    path('proyectos/<uuid:pk>/', ver_proyecto, name='ver_proyecto'),
    path('proyectos/<uuid:pk>/ligar/', ligar_proyecto, name='ligar_proyecto'),
    path('proyectos/<uuid:pk>/datos/', datos_proyecto, name='datos_proyecto'),
    path('proyectos/<uuid:pk>/hitos/avanzar/', avanzar_hito, name='avanzar_hito'),
    path('proyectos/<uuid:pk>/hitos/retroceder/', retroceder_hito, name='retroceder_hito'),
    path('proyectos/<uuid:pk>/hitos/', editar_hitos, name='editar_hitos'),
    path('proyectos/<uuid:pk>/encargados/', editar_encargados, name='editar_encargados'),
    path('proyectos/<uuid:pk>/archivos/', archivos_proyecto, name='archivos_proyecto'),
    path('proyectos/<uuid:pk>/carpetas/', crear_carpeta, name='crear_carpeta_erp'),
    path('proyectos/<uuid:pk>/elementos/', elementos, name='elementos'),
    path('archivos/<uuid:pk>/descarga/', descarga_archivo, name='descarga_archivo'),
    path('modificaciones/', crear_modificacion, name='crear_modificacion'),
    path('modificaciones/<uuid:pk>/', modificacion, name='estado_modificacion'),
    path('modificaciones/<uuid:pk>/adjuntos/', subir_adjuntos, name='subir_adjuntos'),
    path('modificaciones/<uuid:pk>/adjuntos/<uuid:aid>/quitar/', quitar_adjunto, name='quitar_adjunto'),
    path('modificaciones/<uuid:pk>/enviar/', enviar_modificacion, name='enviar_modificacion_erp'),
    path('modificaciones/<uuid:pk>/eliminar/', eliminar_modificacion, name='eliminar_modificacion'),
]
