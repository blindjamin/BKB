"""API del ERP (/api/erp/): PC1 a PC1i, PC16 a PC21."""

from datetime import date
from unittest.mock import patch

from django.core import mail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from accounts.models import Rol, Usuario
from documentos import storage
from documentos.models import (Accion, Archivo, Carpeta, DescargaLog, EstadoArchivo, EstadoModificacion, Hito, Modificacion,
                               Proyecto, RechazoRevision, RegistroAccion)
from documentos.tests.ayudantes import crear_empresa, crear_proyecto

CLAVE = 'clave-del-erp'
AUTH = {'HTTP_AUTHORIZATION': f'Bearer {CLAVE}'}
ING = ['ing@bkb.test']
SPACE = override_settings(
    SPACES_KEY='k', SPACES_SECRET='s', SPACES_BUCKET='bkb-space', SPACES_REGION='nyc3',
    SPACES_ENDPOINT='https://nyc3.digitaloceanspaces.com', SPACES_PREFIX='portal-dev/', MAX_UPLOAD_MB=50)


@SPACE
@override_settings(PORTAL_ERP_TOKEN=CLAVE, AVISO_INGENIERIA_CORREOS=ING)
class ApiErpBase(TestCase):
    def setUp(self):
        self.personal = Usuario.objects.create_user('personal@bkb.cl', 'Clave123!', rol=Rol.PERSONAL, nombre='Ana BKB')
        self.cliente = Usuario.objects.create_user('cli@empresa.cl', 'Clave123!', rol=Rol.CLIENTE, nombre='Cli')
        self.empresa = crear_empresa(self.cliente, nombre='Alfa SpA', rut='76.123.456-K')
        p = patch.object(storage, '_cliente')  # el Space simulado
        self.s3 = p.start().return_value
        self.addCleanup(p.stop)

    def get(self, nombre, args=None, auth=AUTH, **params):
        return self.client.get(reverse(f'api_erp:{nombre}', args=args), params, secure=True, **auth)

    def post(self, nombre, datos, args=None, auth=AUTH, **extra):
        if isinstance(datos, dict) and not extra.get('multipart'):
            extra.update(data=datos, content_type='application/json')
        else:
            extra.pop('multipart', None)
            extra.update(data=datos)
        return self.client.post(reverse(f'api_erp:{nombre}', args=args), secure=True, **auth, **extra)

    def datos_proyecto(self, **extra):
        return {'empresa': str(self.empresa.pk), 'nombre': 'Tablero ERP', 'fecha_inicio': '2026-02-01',
                'fecha_termino': '2026-08-01', 'encargados_bkb': [str(self.personal.pk)],
                'encargados': [{'nombre': 'Cli', 'email': self.cliente.email}],
                'hitos': ['Diseño', 'Montaje'], **extra}


class ClaveTests(ApiErpBase):
    @override_settings(PORTAL_ERP_TOKEN='')
    def test_sin_clave_configurada_es_404(self):
        self.assertEqual(self.get('personal').status_code, 404)
        self.assertEqual(self.get('personal', auth={}).status_code, 404)

    @override_settings(PORTAL_ERP_TOKEN='')
    def test_sin_clave_configurada_un_metodo_equivocado_tambien_es_404(self):
        r = self.client.get('/api/erp/proyectos/', secure=True, **AUTH)
        self.assertEqual(r.status_code, 404)

    def test_clave_mala_o_ausente_es_401(self):
        self.assertEqual(self.get('personal', auth={'HTTP_AUTHORIZATION': 'Bearer mala'}).status_code, 401)
        self.assertEqual(self.get('personal', auth={}).status_code, 401)
        self.assertEqual(self.get('personal').status_code, 200)

    @override_settings(DEBUG=False)
    def test_exige_https_fuera_de_debug(self):
        r = self.client.get(reverse('api_erp:personal'), **AUTH)  # sin secure=True
        self.assertEqual(r.status_code, 403)


class ConsultasTests(ApiErpBase):
    def test_personal_lista_solo_a_quien_puede_ser_encargado_y_no_al_tecnico(self):
        from documentos.api_erp import usuario_erp
        usuario_erp()
        correos = [u['email'] for u in self.get('personal').json()['personal']]
        self.assertEqual(correos, ['personal@bkb.cl'])

    def test_usuario_tecnico_es_perezoso_personal_y_sin_contrasena(self):
        from documentos.api_erp import usuario_erp
        self.assertFalse(Usuario.objects.filter(email='sistema-erp@empresabkb.cl').exists())
        u = usuario_erp()
        self.assertEqual(usuario_erp().pk, u.pk)
        self.assertEqual(u.rol, Rol.PERSONAL)
        self.assertFalse(u.has_usable_password() or u.is_superuser)

    def test_empresa_por_rut_normalizado_con_sus_encargados_y_proyectos_vivos_sin_ligar(self):
        libre = crear_proyecto(self.empresa, nombre='Libre')
        crear_proyecto(self.empresa, nombre='Ligado', codigo_erp='X-1')
        papelera = crear_proyecto(self.empresa, nombre='En papelera', eliminado_en=timezone.now())
        for rut in ('76123456k', '76.123.456-K', '76123456-k'):
            e = self.get('empresas', rut=rut).json()['empresas']
            self.assertEqual(len(e), 1, rut)
        self.assertEqual(e[0]['encargados'][0]['email'], self.cliente.email)
        self.assertEqual([p['id'] for p in e[0]['proyectos']], [str(libre.pk)])  # PC1h
        self.assertNotIn(str(papelera.pk), str(e))

    def test_empresa_por_nombre_si_no_hay_rut(self):
        self.assertEqual(len(self.get('empresas', q='alf').json()['empresas']), 1)
        self.assertEqual(self.get('empresas', q='zzz').json()['empresas'], [])
        self.assertEqual(self.get('empresas').status_code, 400)


class CrearProyectoTests(ApiErpBase):
    def test_crea_con_los_hitos_y_la_revision_del_erp_en_ese_orden(self):  # PC1i
        r = self.post('crear_proyecto', self.datos_proyecto(revision_nombre='Aceptación', codigo_erp='OT-1'))
        self.assertEqual(r.status_code, 201, r.content)
        p = Proyecto.objects.get(codigo_erp='OT-1')
        self.assertEqual([(h.orden, h.nombre, h.es_revision) for h in p.hitos.all()],
                         [(1, 'Diseño', False), (2, 'Montaje', False), (3, 'Aceptación', True)])
        self.assertEqual(list(p.encargados_bkb.all()), [self.personal])
        self.assertEqual(p.estado, 'activo')
        self.assertTrue(RegistroAccion.objects.filter(accion=Accion.ERP_PROYECTO_CREADO, usuario__email='sistema-erp@empresabkb.cl').exists())

    def test_revision_por_defecto_se_llama_revision(self):
        self.post('crear_proyecto', self.datos_proyecto(codigo_erp='OT-2'))
        self.assertEqual(Proyecto.objects.get(codigo_erp='OT-2').hitos.last().nombre, 'Revisión')

    def test_sin_lista_el_modelo_sigue_creando_los_6_de_hoy(self):
        p = crear_proyecto(self.empresa, nombre='Portal')
        p.crear_hitos_estandar()
        self.assertEqual([h.nombre for h in p.hitos.all()], ['Compras', 'Armado', 'Cableado', 'Pruebas', 'Entrega', 'Revisión'])
        self.assertEqual(p.hitos.filter(es_revision=True).count(), 1)

    def test_lista_de_hitos_invalida_vuelve_como_error_del_campo_hitos(self):
        malas = [[], ['x'] * 2, ['a', ' '], ['a'] * 1 + ['b' * 201], [f'h{n}' for n in range(21)], ['a', 'Revisión'], 'texto']
        for hitos in malas:
            r = self.post('crear_proyecto', self.datos_proyecto(hitos=hitos))
            self.assertEqual(r.status_code, 400, hitos)
            self.assertIn('hitos', r.json()['errores'], hitos)
        self.assertFalse(Proyecto.objects.filter(nombre='Tablero ERP').exists())

    def test_correo_de_inicio_e_invitacion_al_encargado_nuevo(self):
        datos = self.datos_proyecto(codigo_erp='OT-3')
        datos['encargados'].append({'nombre': 'Nuevo', 'email': 'nuevo@empresa.cl'})
        self.assertEqual(self.post('crear_proyecto', datos).status_code, 201)
        asuntos = [m.subject for m in mail.outbox]
        self.assertIn('Invitación al Portal BKB', asuntos)
        inicio = next(m for m in mail.outbox if m.subject.startswith('Inicio del proyecto'))
        self.assertCountEqual(inicio.to, [self.cliente.email, 'nuevo@empresa.cl'])
        self.assertEqual(Usuario.objects.get(email='nuevo@empresa.cl').rol, Rol.CLIENTE)

    def test_el_mismo_codigo_erp_no_se_duplica(self):
        datos = self.datos_proyecto(codigo_erp='OT-4')
        a = self.post('crear_proyecto', datos)
        mail.outbox.clear()
        b = self.post('crear_proyecto', datos)
        self.assertEqual((a.status_code, b.status_code), (201, 200))
        self.assertEqual(a.json()['proyecto']['id'], b.json()['proyecto']['id'])
        self.assertFalse(b.json()['creado'])
        self.assertEqual(Proyecto.objects.filter(codigo_erp='OT-4').count(), 1)
        self.assertEqual(mail.outbox, [])

    def test_los_errores_vuelven_campo_por_campo(self):
        r = self.post('crear_proyecto', {'empresa': str(self.empresa.pk), 'nombre': ' ', 'fecha_inicio': '2026-05-01',
                                         'fecha_termino': '2026-01-01', 'hitos': ['a'],
                                         'encargados': [{'nombre': '', 'email': self.personal.email}]})
        self.assertEqual(r.status_code, 400)
        errores = r.json()['errores']
        for campo in ('nombre', 'fecha_termino', 'encargados-0-email'):
            self.assertIn(campo, errores)
        self.assertFalse(Proyecto.objects.filter(empresa=self.empresa).exists())

    def test_sin_encargados_es_error(self):
        r = self.post('crear_proyecto', self.datos_proyecto(encargados=[]))
        self.assertIn('encargados', r.json()['errores'])

    def test_crea_la_empresa_nueva_si_se_pide(self):
        datos = self.datos_proyecto()
        datos.pop('empresa')
        datos['empresa_nueva'] = {'nombre': 'Beta Ltda', 'rut': '77.000.000-1'}
        self.assertEqual(self.post('crear_proyecto', datos).status_code, 201)
        self.assertEqual(Proyecto.objects.get(nombre='Tablero ERP').empresa.nombre, 'Beta Ltda')
        datos['empresa_nueva'] = {'nombre': ''}
        self.assertIn('empresa_nueva.nombre', self.post('crear_proyecto', datos).json()['errores'])


class LigarYDatosTests(ApiErpBase):
    def setUp(self):
        super().setUp()
        self.p = crear_proyecto(self.empresa, self.cliente, nombre='Existente')
        self.p.encargados_bkb.add(self.personal)

    def test_ligar_y_desligar_sin_mandar_correos_y_con_registro(self):
        r = self.post('ligar_proyecto', {'codigo_erp': 'OT-9'}, args=[self.p.pk])
        self.assertEqual(r.json()['proyecto']['codigo_erp'], 'OT-9')
        self.post('ligar_proyecto', {'codigo_erp': ''}, args=[self.p.pk])
        self.p.refresh_from_db()
        self.assertIsNone(self.p.codigo_erp)
        self.assertEqual(mail.outbox, [])
        self.assertEqual(list(RegistroAccion.objects.order_by('fecha').values_list('accion', flat=True)),
                         [Accion.ERP_PROYECTO_LIGADO, Accion.ERP_PROYECTO_DESLIGADO])

    def test_un_codigo_no_se_liga_a_dos_proyectos(self):
        crear_proyecto(self.empresa, nombre='Otro', codigo_erp='OT-9')
        self.assertEqual(self.post('ligar_proyecto', {'codigo_erp': 'OT-9'}, args=[self.p.pk]).status_code, 409)

    def test_proyecto_en_la_papelera_no_se_liga(self):
        self.p.eliminado_en = timezone.now()
        self.p.save()
        self.assertEqual(self.post('ligar_proyecto', {'codigo_erp': 'OT-9'}, args=[self.p.pk]).status_code, 404)

    def test_ver_proyecto_dice_a_quien_le_llega_el_correo(self):  # PC10
        r = self.get('ver_proyecto', args=[self.p.pk])
        self.assertEqual(r.json()['destinatarios'], self.p.correos_encargados())
        self.assertIn('cli@empresa.cl', r.json()['destinatarios'])
        self.assertEqual(self.get('ver_proyecto', args=[self.p.pk], auth={}).status_code, 401)
        self.p.eliminado_en = timezone.now()
        self.p.save()
        self.assertEqual(self.get('ver_proyecto', args=[self.p.pk]).status_code, 404)

    def test_datos_cambia_nombre_y_termino_sin_tocar_encargados_ni_inicio(self):
        r = self.post('datos_proyecto', {'nombre': 'Renombrado', 'fecha_termino': '2027-03-01'}, args=[self.p.pk])
        self.assertEqual(r.status_code, 200, r.content)
        self.p.refresh_from_db()
        self.assertEqual((self.p.nombre, self.p.fecha_termino, self.p.fecha_inicio),
                         ('Renombrado', date(2027, 3, 1), date(2026, 1, 1)))
        self.assertEqual(list(self.p.encargados.all()), [self.cliente])
        self.assertEqual(list(self.p.encargados_bkb.all()), [self.personal])

    def test_datos_valida_que_el_termino_no_sea_anterior_al_inicio(self):  # A3
        r = self.post('datos_proyecto', {'nombre': 'X', 'fecha_termino': '2025-01-01'}, args=[self.p.pk])
        self.assertEqual(r.status_code, 400)
        self.assertIn('fecha_termino', r.json()['errores'])
        self.p.refresh_from_db()
        self.assertEqual(self.p.nombre, 'Existente')




class ProyectoLigadoBase(ApiErpBase):
    def setUp(self):
        super().setUp()
        self.p = crear_proyecto(self.empresa, self.cliente, nombre='Ligado', codigo_erp='OT-7')
        self.p.encargados_bkb.add(self.personal)
        self.p.crear_hitos_estandar(['Diseño', 'Montaje'])

    def hitos(self):
        return list(self.p.hitos.all())


class ProyectoCompletoTests(ProyectoLigadoBase):
    def test_ver_proyecto_trae_hitos_encargados_y_revision(self):
        self.p.marcar_siguiente_hito(self.personal)
        RechazoRevision.objects.create(proyecto=self.p, usuario=self.cliente, motivo='Falta algo')
        j = self.get('ver_proyecto', args=[self.p.pk]).json()
        self.assertEqual(j['codigo_erp'], 'OT-7')
        self.assertEqual((j['fecha_inicio'], j['fecha_termino']), ('2026-01-01', '2026-12-31'))
        self.assertEqual([e['email'] for e in j['encargados']], ['cli@empresa.cl'])
        self.assertEqual(j['encargados_bkb'], [str(self.personal.pk)])
        self.assertEqual([(h['nombre'], h['es_revision'], h['cumplido_por']) for h in j['hitos']],
                         [('Diseño', False, 'Ana BKB'), ('Montaje', False, None), ('Revisión', True, None)])
        self.assertEqual(j['rechazos_revision'][0]['motivo'], 'Falta algo')
        self.assertEqual(j['revision'], {'aceptada_en': None, 'aceptada_por': None})
        self.assertIsNone(j['finalizado_en'])


class HitosApiTests(ProyectoLigadoBase):
    def test_avanzar_marca_el_siguiente_nunca_la_revision_y_avisa_si_se_pide(self):
        r = self.post('avanzar_hito', {'avisar': True}, args=[self.p.pk])
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()['hitos'][0]['cumplido_por'], 'ERP BKB')
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.cliente.email])
        mail.outbox.clear()
        self.post('avanzar_hito', {'avisar': False}, args=[self.p.pk])
        self.assertEqual(mail.outbox, [])
        r = self.post('avanzar_hito', {}, args=[self.p.pk])  # solo queda la Revisión: la responde el cliente
        self.assertEqual(r.status_code, 409)
        self.assertFalse(self.hitos()[-1].cumplido)

    def test_retroceder_deshace_el_ultimo_y_no_si_esta_finalizado(self):  # A6
        self.assertEqual(self.post('retroceder_hito', {}, args=[self.p.pk]).status_code, 409)  # nada que deshacer
        self.post('avanzar_hito', {}, args=[self.p.pk])
        self.assertEqual(self.post('retroceder_hito', {}, args=[self.p.pk]).status_code, 200)
        self.assertFalse(self.hitos()[0].cumplido)
        self.post('avanzar_hito', {}, args=[self.p.pk])
        self.p.finalizado_en = timezone.now()
        self.p.save()
        self.assertEqual(self.post('retroceder_hito', {}, args=[self.p.pk]).status_code, 409)
        self.assertTrue(self.hitos()[0].cumplido)

    def test_editar_renombra_agrega_quita_y_reordena_dejando_la_revision_al_final(self):
        d, m, rev = self.hitos()
        r = self.post('editar_hitos', {'hitos': [{'nombre': 'Nuevo'}, {'id': str(m.pk), 'nombre': 'Montaje 2'}],
                                       'revision_nombre': 'Aceptación'}, args=[self.p.pk])
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual([(h.orden, h.nombre, h.es_revision) for h in self.hitos()],
                         [(1, 'Nuevo', False), (2, 'Montaje 2', False), (3, 'Aceptación', True)])
        self.assertFalse(Hito.objects.filter(pk=d.pk).exists())  # Diseño no venía: se quitó
        self.assertEqual(Hito.objects.get(pk=rev.pk).orden, 3)

    def test_editar_no_quita_cumplidos_ni_los_pone_tras_pendientes_ni_si_finalizado(self):  # A2, A4
        d, m, _ = self.hitos()
        self.p.marcar_siguiente_hito(self.personal)
        r = self.post('editar_hitos', {'hitos': [{'id': str(m.pk), 'nombre': 'Montaje'}]}, args=[self.p.pk])
        self.assertEqual((r.status_code, 'hitos' in r.json()['errores']), (400, True))  # quitar uno cumplido
        r = self.post('editar_hitos', {'hitos': [{'id': str(m.pk), 'nombre': 'Montaje'}, {'id': str(d.pk), 'nombre': 'Diseño'}]},
                      args=[self.p.pk])
        self.assertEqual(r.status_code, 400)  # el cumplido quedaría después del pendiente
        r = self.post('editar_hitos', {'hitos': [{'id': str(d.pk), 'nombre': 'a'}, {'nombre': 'A'}]}, args=[self.p.pk])
        self.assertEqual(r.status_code, 400)  # nombres repetidos (_validar_hitos)
        self.assertEqual([h.nombre for h in self.hitos()], ['Diseño', 'Montaje', 'Revisión'])
        self.p.finalizado_en = timezone.now()
        self.p.save()
        r = self.post('editar_hitos', {'hitos': [{'id': str(d.pk), 'nombre': 'Diseño'}]}, args=[self.p.pk])
        self.assertEqual(r.status_code, 409)


class EncargadosApiTests(ProyectoLigadoBase):
    def test_cambia_encargados_bkb_inicio_e_invita_al_nuevo(self):
        otro = Usuario.objects.create_user('otro@bkb.cl', 'Clave123!', rol=Rol.PERSONAL, nombre='Otro')
        r = self.post('editar_encargados', {
            'encargados': [{'nombre': 'Nuevo', 'email': 'nuevo@empresa.cl'}], 'encargados_bkb': [str(otro.pk)],
            'fecha_inicio': '2026-03-01'}, args=[self.p.pk])
        self.assertEqual(r.status_code, 200, r.content)
        self.p.refresh_from_db()
        self.assertEqual([u.email for u in self.p.encargados.all()], ['nuevo@empresa.cl'])  # el anterior se quitó
        self.assertEqual(list(self.p.encargados_bkb.all()), [otro])
        self.assertEqual(self.p.fecha_inicio, date(2026, 3, 1))
        self.assertIn('Invitación al Portal BKB', [m.subject for m in mail.outbox])

    def test_exige_uno_no_acepta_personal_ni_inicio_posterior_al_termino(self):  # E2, E5, A3
        for datos, campo in (({'encargados': []}, 'encargados'),
                             ({'encargados': [{'nombre': 'x', 'email': self.personal.email}]}, 'encargados-0-email'),
                             ({'encargados': [{'nombre': 'x', 'email': self.cliente.email}], 'fecha_inicio': '2027-01-01'},
                              'fecha_termino')):
            r = self.post('editar_encargados', datos, args=[self.p.pk])
            self.assertEqual(r.status_code, 400, datos)
            self.assertIn(campo, r.json()['errores'])
        self.assertEqual(list(self.p.encargados.all()), [self.cliente])


class ArchivosApiTests(ProyectoLigadoBase):
    def pdf(self, nombre='plano.pdf', datos=b'%PDF'):
        return SimpleUploadedFile(nombre, datos, content_type='application/pdf')

    def subir(self, **extra):
        return self.post('archivos_proyecto', {'archivos': [self.pdf()], **extra}, args=[self.p.pk], multipart=True)

    def carpeta(self, nombre='Planos', padre=None):
        r = self.post('crear_carpeta_erp', {'nombre': nombre, 'padre': padre}, args=[self.p.pk])
        return r.json()['carpeta']['id'] if r.status_code == 201 else r

    def test_sube_a_una_carpeta_y_el_listado_no_trae_adjuntos_de_modificaciones(self):
        cid = self.carpeta()
        r = self.subir(carpeta=cid)
        self.assertEqual(r.status_code, 201, r.content)
        a = Archivo.objects.get()
        self.assertEqual((str(a.carpeta_id), a.estado, a.subido_por.email), (cid, EstadoArchivo.DISPONIBLE, 'sistema-erp@empresabkb.cl'))
        self.assertEqual(self.s3.put_object.call_args.kwargs['Key'], a.clave_space)
        Archivo.objects.create(proyecto=self.p, nombre_original='adj.pdf', clave_space='portal-dev/x', tamano=1, tipo='a',
                               subido_por=a.subido_por, estado=EstadoArchivo.DISPONIBLE,
                               modificacion=Modificacion.objects.create(proyecto=self.p, titulo='t', descripcion='d', creada_por=a.subido_por))
        j = self.get('archivos_proyecto', args=[self.p.pk]).json()
        self.assertEqual([x['nombre'] for x in j['archivos']], ['plano.pdf'])
        self.assertEqual(j['carpetas'], [{'id': cid, 'nombre': 'Planos', 'padre': None}])

    def test_rechaza_extension_vacio_y_carpeta_ajena(self):
        for archivo in (SimpleUploadedFile('virus.exe', b'x'), SimpleUploadedFile('vacio.pdf', b'')):
            r = self.post('archivos_proyecto', {'archivos': [archivo]}, args=[self.p.pk], multipart=True)
            self.assertEqual(r.status_code, 400)
        self.assertEqual(self.subir(carpeta='no-es-uuid').status_code, 400)
        self.assertFalse(Archivo.objects.exists())

    def test_carpetas_validan_nombre_duplicado_y_profundidad(self):  # C1 a C3
        self.assertEqual(self.post('crear_carpeta_erp', {'nombre': 'a/b'}, args=[self.p.pk]).status_code, 400)
        self.carpeta('Planos')
        self.assertEqual(self.post('crear_carpeta_erp', {'nombre': 'planos'}, args=[self.p.pk]).status_code, 400)
        padre = None
        for n in range(8):
            padre = self.carpeta(f'n{n}', padre)
        self.assertEqual(self.post('crear_carpeta_erp', {'nombre': 'tope', 'padre': padre}, args=[self.p.pk]).status_code, 400)

    def test_renombrar_mover_papelera_y_restaurar(self):
        cid, c2 = self.carpeta('A'), self.carpeta('B')
        aid = str(Archivo.objects.get(pk=self.subir(carpeta=cid).json()['archivos'][0]['id']).pk)
        def el(**d):
            return self.post('elementos', d, args=[self.p.pk])
        self.assertEqual(el(accion='renombrar', archivos=[aid], nombre='plano final.pdf').status_code, 200)
        self.assertEqual(Archivo.objects.get().nombre_original, 'plano final.pdf')  # la extensión no se duplica
        self.assertEqual(el(accion='renombrar', carpetas=[cid], nombre='B').status_code, 400)  # R1: ya existe
        self.assertEqual(el(accion='mover', carpetas=[cid], destino=cid).status_code, 400)  # R3: dentro de sí misma
        self.assertEqual(el(accion='mover', archivos=[aid], destino=c2).status_code, 200)
        self.assertEqual(str(Archivo.objects.get().carpeta_id), c2)
        self.assertEqual(el(accion='papelera', carpetas=[c2]).status_code, 200)  # con su archivo
        self.assertTrue(Archivo.objects.get().eliminado_en)
        j = self.get('archivos_proyecto', args=[self.p.pk]).json()
        self.assertEqual([c['nombre'] for c in j['papelera']['carpetas']], ['B'])
        self.assertEqual(j['papelera']['archivos'], [])  # se fue con la carpeta
        self.carpeta('B')  # mientras tanto nace otra igual
        self.assertEqual(el(accion='restaurar', carpetas=[c2]).status_code, 200)
        self.assertEqual(Carpeta.objects.get(pk=c2).nombre, 'B (2)')  # nombre_libre
        self.assertIsNone(Archivo.objects.get().eliminado_en)
        self.assertEqual(list(RegistroAccion.objects.order_by('fecha').values_list('accion', flat=True)),
                         [Accion.CARPETA_PAPELERA, Accion.CARPETA_RESTAURADA])
        self.assertEqual(el(accion='papelera', archivos=[aid]).status_code, 200)
        self.assertEqual(el(accion='restaurar', archivos=[aid]).status_code, 200)
        self.assertEqual(el(accion='papelera', archivos=[str(self.p.pk)]).status_code, 400)  # id ajeno
        self.assertEqual(el(accion='baila', archivos=[aid]).status_code, 400)

    def test_descarga_firma_y_registra_con_el_usuario_erp(self):
        aid = self.subir().json()['archivos'][0]['id']
        self.s3.generate_presigned_url.return_value = 'https://space/firmada'
        r = self.get('descarga_archivo', args=[aid])
        self.assertEqual(r.json(), {'url': 'https://space/firmada'})
        self.assertEqual(DescargaLog.objects.get().usuario.email, 'sistema-erp@empresabkb.cl')
        Archivo.objects.update(eliminado_en=timezone.now())
        self.assertEqual(self.get('descarga_archivo', args=[aid]).status_code, 404)


class ModificacionesTests(ApiErpBase):
    def setUp(self):
        super().setUp()
        self.p = crear_proyecto(self.empresa, self.cliente, nombre='Para modificar')
        self.s3.get_object.side_effect = lambda **kw: {'Body': type('B', (), {'read': lambda s: b'contenido'})()}

    def datos(self, **extra):
        return {'proyecto': str(self.p.pk), 'titulo': 'Cambiar tablero', 'descripcion': 'Detalle',
                'origen_erp': 'MOD-1', 'creada_por_nombre': 'Pedro ERP', **extra}

    def borrador(self, **extra):
        return self.post('crear_modificacion', self.datos(**extra)).json()['id']

    def adjuntar(self, mid, nombre='plano.pdf'):
        return self.post('subir_adjuntos', {'archivos': [SimpleUploadedFile(nombre, b'%PDF', content_type='application/pdf')]},
                         args=[mid], multipart=True)

    def test_crea_un_borrador_sin_enviar_ni_mandar_correos(self):
        r = self.post('crear_modificacion', self.datos())
        self.assertEqual(r.status_code, 201, r.content)
        m = Modificacion.objects.get()
        self.assertEqual((m.origen_erp, m.creada_por_nombre, m.correos_enviados, m.enviada_en),
                         ('MOD-1', 'Pedro ERP', 0, None))
        self.assertEqual(m.creada_por.email, 'sistema-erp@empresabkb.cl')
        self.assertEqual(mail.outbox, [])
        # también acepta el formulario de antes
        self.assertEqual(self.post('crear_modificacion', self.datos(origen_erp='MOD-2'), multipart=True).status_code, 201)

    def test_el_mismo_origen_erp_crea_una_sola(self):
        a = self.post('crear_modificacion', self.datos())
        b = self.post('crear_modificacion', self.datos())
        self.assertEqual((a.status_code, b.status_code), (201, 200))
        self.assertEqual(a.json()['id'], b.json()['id'])
        self.assertEqual(Modificacion.objects.count(), 1)

    def test_validaciones(self):
        for cambio in ({'titulo': ''}, {'creada_por_nombre': ''}, {'proyecto': 'no-es-uuid'},
                       {'copiar_adjuntos_de': 'no-es-uuid'}):
            self.assertEqual(self.post('crear_modificacion', self.datos(**cambio)).status_code, 400, cambio)
        self.assertFalse(Modificacion.objects.exists())

    def test_proyecto_en_la_papelera_no_recibe_modificaciones(self):
        self.p.eliminado_en = timezone.now()
        self.p.save()
        self.assertEqual(self.post('crear_modificacion', self.datos()).status_code, 400)

    def test_adjuntos_se_suben_se_listan_y_se_quitan_a_la_papelera(self):
        mid = self.borrador()
        r = self.adjuntar(mid)
        self.assertEqual(r.status_code, 201, r.content)
        aid = r.json()[0]['id']
        self.assertEqual(r.json()[0]['nombre'], 'plano.pdf')
        a = Archivo.objects.get()
        self.assertEqual((a.estado, str(a.modificacion_id), a.carpeta), (EstadoArchivo.DISPONIBLE, mid, None))
        self.assertEqual([x['id'] for x in self.get('estado_modificacion', args=[mid]).json()['adjuntos']], [aid])
        self.assertEqual(self.adjuntar(mid, 'virus.exe').status_code, 400)
        self.assertEqual(self.post('quitar_adjunto', {}, args=[mid, aid]).status_code, 200)
        a.refresh_from_db()
        self.assertTrue(a.eliminado_en)
        self.assertEqual(self.get('estado_modificacion', args=[mid]).json()['adjuntos'], [])
        self.assertTrue(RegistroAccion.objects.filter(accion=Accion.ARCHIVO_PAPELERA).exists())
        self.assertEqual(self.post('quitar_adjunto', {}, args=[mid, aid]).status_code, 404)

    def test_editar_el_borrador_y_no_el_enviado(self):
        mid = self.borrador()
        r = self.post('estado_modificacion', {'titulo': 'Otro', 'descripcion': 'Nuevo'}, args=[mid])
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(Modificacion.objects.get().titulo, 'Otro')
        self.assertEqual(self.post('estado_modificacion', {'titulo': '', 'descripcion': 'x'}, args=[mid]).status_code, 400)
        Modificacion.objects.update(enviada_en=timezone.now())
        self.assertEqual(self.post('estado_modificacion', {'titulo': 'Z', 'descripcion': 'x'}, args=[mid]).status_code, 409)
        self.assertEqual(Modificacion.objects.get().titulo, 'Otro')

    def test_enviar_guarda_el_texto_final_manda_los_correos_y_no_se_repite(self):
        mid = self.borrador()
        self.adjuntar(mid)
        r = self.post('enviar_modificacion_erp', {'titulo': 'Final', 'descripcion': 'Texto final', 'creada_por_nombre': 'Pedro ERP'},
                      args=[mid])
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual((r.json()['destinatarios'], r.json()['correo_enviado']), ([self.cliente.email], True))
        m = Modificacion.objects.get()
        self.assertEqual((m.titulo, m.descripcion, m.correos_enviados, m.estado), ('Final', 'Texto final', 1, EstadoModificacion.PENDIENTE))
        self.assertIsNotNone(m.enviada_en)
        cliente, ingenieria = mail.outbox
        self.assertEqual((cliente.to, cliente.attachments[0][0], ingenieria.to), ([self.cliente.email], 'plano.pdf', ING))
        mail.outbox.clear()
        again = self.post('enviar_modificacion_erp', {'titulo': 'Final', 'descripcion': 'x', 'creada_por_nombre': 'P'}, args=[mid])
        self.assertEqual(again.status_code, 409)
        self.assertEqual(mail.outbox, [])
        self.assertEqual(self.adjuntar(mid).status_code, 409)  # ya enviada: sin más adjuntos
        self.assertEqual(self.post('enviar_modificacion_erp', {'titulo': '', 'descripcion': 'x', 'creada_por_nombre': 'P'},
                                   args=[self.borrador(origen_erp='MOD-9')]).status_code, 400)

    def test_nueva_copia_los_adjuntos_de_la_rechazada_en_el_space(self):  # PB10
        viejo = self.borrador()
        self.adjuntar(viejo)
        r = self.post('crear_modificacion', self.datos(origen_erp='MOD-2', copiar_adjuntos_de=viejo))
        self.assertEqual(r.status_code, 201, r.content)
        nueva = Modificacion.objects.get(origen_erp='MOD-2')
        copia = nueva.adjuntos.get()
        self.assertEqual((copia.nombre_original, copia.estado), ('plano.pdf', EstadoArchivo.DISPONIBLE))
        original = Archivo.objects.get(modificacion_id=viejo)
        self.assertNotEqual(copia.clave_space, original.clave_space)
        self.assertEqual(self.s3.copy_object.call_args.kwargs['Key'], copia.clave_space)
        otro = crear_proyecto(self.empresa, self.cliente, nombre='Otro')
        m_otro = Modificacion.objects.create(proyecto=otro, titulo='t', descripcion='d', creada_por=copia.subido_por)
        self.assertEqual(self.post('crear_modificacion', self.datos(origen_erp='MOD-3', copiar_adjuntos_de=str(m_otro.pk))).status_code, 400)

    def test_eliminar_borra_el_borrador_con_sus_adjuntos_pero_no_el_enviado(self):  # PB11
        mid = self.borrador()
        self.adjuntar(mid)
        self.assertEqual(self.post('eliminar_modificacion', {}, args=[mid]).status_code, 200)
        self.assertFalse(Modificacion.objects.exists() or Archivo.objects.exists())
        self.assertTrue(RegistroAccion.objects.filter(accion=Accion.ARCHIVO_PAPELERA, objeto='plano.pdf').exists())
        enviada = self.borrador(origen_erp='MOD-2')
        Modificacion.objects.update(enviada_en=timezone.now())
        self.assertEqual(self.post('eliminar_modificacion', {}, args=[enviada]).status_code, 409)
        self.assertEqual(Modificacion.objects.count(), 1)

    def test_el_estado_se_lee_despues_de_que_el_cliente_responde(self):
        mid = self.borrador()
        Modificacion.objects.filter(pk=mid).update(
            enviada_en=timezone.now(), correos_enviados=1,
            estado=EstadoModificacion.RECHAZADA, respondida_por=self.cliente, respondida_en=timezone.now(),
            motivo_rechazo='Falta el plano')
        r = self.get('estado_modificacion', args=[mid]).json()
        self.assertEqual((r['estado'], r['respondida_por'], r['motivo_rechazo'], r['proyecto_eliminado']),
                         ('rechazada', 'Cli', 'Falta el plano', False))
        self.p.eliminado_en = timezone.now()
        self.p.save()
        self.assertTrue(self.get('estado_modificacion', args=[mid]).json()['proyecto_eliminado'])  # PC1h

    def test_el_personal_ve_quien_la_envio_desde_el_erp_y_el_cliente_no(self):  # PC21
        mid = self.borrador()
        self.post('enviar_modificacion_erp', {'titulo': 'T', 'descripcion': 'D', 'creada_por_nombre': 'Pedro ERP'}, args=[mid])
        self.client.force_login(self.personal)
        for url in (reverse('documentos:detalle_modificacion', args=[mid]), reverse('documentos:detalle_proyecto', args=[self.p.pk]) + '?vista=modificaciones'):
            self.assertContains(self.client.get(url), 'Enviada desde el ERP por Pedro ERP')
        self.client.force_login(self.cliente)
        for url in (reverse('documentos:detalle_modificacion', args=[mid]), reverse('documentos:detalle_proyecto', args=[self.p.pk]) + '?vista=modificaciones'):
            self.assertNotContains(self.client.get(url), 'desde el ERP')
