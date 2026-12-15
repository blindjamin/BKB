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
from documentos.models import Accion, Archivo, EstadoArchivo, EstadoModificacion, Modificacion, Proyecto, RegistroAccion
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


class ModificacionesTests(ApiErpBase):
    def setUp(self):
        super().setUp()
        self.p = crear_proyecto(self.empresa, self.cliente, nombre='Para modificar')
        self.s3.get_object.side_effect = lambda **kw: {'Body': type('B', (), {'read': lambda s: b'contenido'})()}

    def datos(self, **extra):
        return {'proyecto': str(self.p.pk), 'titulo': 'Cambiar tablero', 'descripcion': 'Detalle',
                'origen_erp': 'MOD-1', 'creada_por_nombre': 'Pedro ERP',
                'archivos': SimpleUploadedFile('plano.pdf', b'%PDF-1.4', content_type='application/pdf'), **extra}

    def test_se_crea_y_se_envia_con_adjunto_y_sale_el_correo(self):
        r = self.post('crear_modificacion', self.datos(), multipart=True)
        self.assertEqual(r.status_code, 201, r.content)
        self.assertEqual(r.json()['destinatarios'], [self.cliente.email])
        m = Modificacion.objects.get()
        self.assertEqual((m.origen_erp, m.creada_por_nombre, m.correos_enviados, m.estado),
                         ('MOD-1', 'Pedro ERP', 1, EstadoModificacion.PENDIENTE))
        self.assertIsNotNone(m.enviada_en)
        self.assertEqual(m.creada_por.email, 'sistema-erp@empresabkb.cl')
        a = Archivo.objects.get()
        self.assertEqual((a.estado, a.modificacion, a.clave_space.startswith(f'portal-dev/{self.p.pk}/')),
                         (EstadoArchivo.DISPONIBLE, m, True))
        self.assertEqual(self.s3.put_object.call_args.kwargs['Key'], a.clave_space)
        cliente, ingenieria = mail.outbox
        self.assertEqual(cliente.to, [self.cliente.email])
        self.assertEqual(cliente.attachments[0][0], 'plano.pdf')
        self.assertEqual(ingenieria.to, ING)

    def test_el_mismo_origen_erp_crea_una_sola(self):
        a = self.post('crear_modificacion', self.datos(), multipart=True)
        mail.outbox.clear()
        b = self.post('crear_modificacion', self.datos(), multipart=True)
        self.assertEqual((a.status_code, b.status_code), (201, 200))
        self.assertEqual(a.json()['id'], b.json()['id'])
        self.assertEqual(Modificacion.objects.count(), 1)
        self.assertEqual(Archivo.objects.count(), 1)
        self.assertEqual(mail.outbox, [])

    def test_si_falla_una_subida_no_se_crea_nada_ni_se_borra_del_space(self):
        self.s3.put_object.side_effect = [None, RuntimeError('Space caído')]
        r = self.post('crear_modificacion', {**self.datos(), 'archivos': [
            SimpleUploadedFile('a.pdf', b'1'), SimpleUploadedFile('b.pdf', b'2')]}, multipart=True)
        self.assertEqual(r.status_code, 502)
        self.assertFalse(Modificacion.objects.exists() or Archivo.objects.exists())
        self.s3.delete_object.assert_not_called()  # docs/04: el portal nunca borra del Space
        self.assertEqual(mail.outbox, [])

    def test_validaciones(self):
        for cambio in ({'titulo': ''}, {'creada_por_nombre': ''}, {'proyecto': 'no-es-uuid'},
                       {'archivos': SimpleUploadedFile('virus.exe', b'x')}):
            self.assertEqual(self.post('crear_modificacion', self.datos(**cambio), multipart=True).status_code, 400, cambio)
        self.assertFalse(Modificacion.objects.exists())

    def test_el_estado_se_lee_despues_de_que_el_cliente_responde(self):
        mid = self.post('crear_modificacion', self.datos(), multipart=True).json()['id']
        antes = self.get('estado_modificacion', args=[mid]).json()
        self.assertEqual((antes['estado'], antes['respondida_por'], antes['correos_enviados']), ('pendiente', None, 1))
        Modificacion.objects.filter(pk=mid).update(
            estado=EstadoModificacion.RECHAZADA, respondida_por=self.cliente, respondida_en=timezone.now(),
            motivo_rechazo='Falta el plano')
        r = self.get('estado_modificacion', args=[mid]).json()
        self.assertEqual((r['estado'], r['respondida_por'], r['motivo_rechazo'], r['proyecto_eliminado']),
                         ('rechazada', 'Cli', 'Falta el plano', False))
        self.p.eliminado_en = timezone.now()
        self.p.save()
        self.assertTrue(self.get('estado_modificacion', args=[mid]).json()['proyecto_eliminado'])  # PC1h

    def test_proyecto_en_la_papelera_no_recibe_modificaciones(self):
        self.p.eliminado_en = timezone.now()
        self.p.save()
        self.assertEqual(self.post('crear_modificacion', self.datos(), multipart=True).status_code, 400)

    def test_el_personal_ve_quien_la_envio_desde_el_erp_y_el_cliente_no(self):  # PC21
        mid = self.post('crear_modificacion', self.datos(), multipart=True).json()['id']
        self.client.force_login(self.personal)
        for url in (reverse('documentos:detalle_modificacion', args=[mid]), reverse('documentos:detalle_proyecto', args=[self.p.pk]) + '?vista=modificaciones'):
            self.assertContains(self.client.get(url), 'Enviada desde el ERP por Pedro ERP')
        self.client.force_login(self.cliente)
        for url in (reverse('documentos:detalle_modificacion', args=[mid]), reverse('documentos:detalle_proyecto', args=[self.p.pk]) + '?vista=modificaciones'):
            self.assertNotContains(self.client.get(url), 'desde el ERP')
