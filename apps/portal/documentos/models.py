import uuid
import zlib

from django.conf import settings
from django.db import models, transaction
from django.db.models import Q
from django.db.models.functions import Lower
from django.utils import timezone


def _uuid_pk():
    return models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)


class Empresa(models.Model):
    id = _uuid_pk()
    nombre = models.CharField(max_length=200)
    rut = models.CharField(max_length=12, blank=True)
    encargados = models.ManyToManyField(settings.AUTH_USER_MODEL, related_name='empresas_a_cargo', blank=True,  # pueden asignarse después
                                        limit_choices_to={'rol': 'cliente'})  # E1, E5 en el admin
    # ponytail: el logo vive en la base (pesa poco y la CSP solo permite imágenes propias); pasar al Space si crecen.
    logo = models.BinaryField(blank=True, default=b'')
    logo_tipo = models.CharField(max_length=20, blank=True)

    class Meta:
        ordering = ['nombre']

    def __str__(self):
        return self.nombre

    @property
    def logo_version(self):
        """Cambia con el contenido: invalida la caché del navegador al subir otro logo."""
        return zlib.crc32(bytes(self.logo))


HITOS_ESTANDAR = ['Compras', 'Armado', 'Cableado', 'Pruebas', 'Entrega', 'Revisión']  # A1


class EstadoProyecto(models.TextChoices):
    ACTIVO = 'activo', 'Activo'
    CERRADO = 'cerrado', 'Cerrado'


class Proyecto(models.Model):
    id = _uuid_pk()
    empresa = models.ForeignKey(Empresa, on_delete=models.PROTECT, related_name='proyectos')
    nombre = models.CharField(max_length=200)
    estado = models.CharField(max_length=10, choices=EstadoProyecto.choices, default=EstadoProyecto.ACTIVO)
    encargados = models.ManyToManyField(settings.AUTH_USER_MODEL, related_name='proyectos_a_cargo',
                                        limit_choices_to={'rol': 'cliente'})  # E2: al menos uno, lo exige el formulario
    encargados_bkb = models.ManyToManyField(settings.AUTH_USER_MODEL, related_name='proyectos_bkb',
                                            limit_choices_to={'rol__in': ['personal', 'jefe']},
                                            verbose_name='encargados BKB')  # E3
    fecha_inicio = models.DateField()  # A3
    fecha_termino = models.DateField()
    finalizado_en = models.DateTimeField(null=True, blank=True)  # A5: se llena al aceptar la Revisión
    # Reciben por correo la línea de hitos cada vez que BKB la cambia; no les da acceso al portal. Uno por línea.
    correos_hitos = models.TextField(blank=True, default='')
    # En la Papelera del jefe (Gestión): nadie lo ve y no envía correos; se restaura o se borra de verdad desde ahí
    eliminado_en = models.DateTimeField(null=True, blank=True)
    eliminado_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
                                      related_name='proyectos_eliminados')
    # PC16: código del proyecto en el ERP; null (no '') para que los sin ligar no choquen en unique
    codigo_erp = models.CharField(max_length=100, null=True, blank=True, unique=True)

    class Meta:
        ordering = ['nombre']

    def __str__(self):
        return f'{self.nombre} ({self.empresa})'

    def lista_correos_hitos(self):
        return self.correos_hitos.split()

    def correos_encargados(self, con_empresa=False):
        """Correos de los encargados cliente, sin repetir; con_empresa suma los de la empresa."""
        usuarios = list(self.encargados.all()) + (list(self.empresa.encargados.all()) if con_empresa else [])
        return list(dict.fromkeys(u.email for u in usuarios))

    @property
    def finalizado(self):
        return self.finalizado_en is not None

    def crear_hitos_estandar(self, nombres=None, revision='Revisión'):  # A1, PC1i
        """Sin lista, los 6 estándar. Con lista (del ERP), esos hitos y al final la Revisión con ese nombre."""
        todos = HITOS_ESTANDAR if nombres is None else [*nombres, revision]
        Hito.objects.bulk_create([
            Hito(proyecto=self, orden=n, nombre=nombre, es_revision=n == len(todos))
            for n, nombre in enumerate(todos, 1)])

    def marcar_siguiente_hito(self, usuario):
        """Marca el primer hito pendiente que no es la Revisión (A5: esa la responde el cliente). None si no queda."""
        with transaction.atomic():
            Proyecto.objects.select_for_update().get(pk=self.pk)  # serializa las operaciones de hitos del proyecto
            hito = self.hitos.filter(cumplido_en__isnull=True, es_revision=False).order_by('orden').first()
            if hito:
                hito.cumplido_en, hito.cumplido_por = timezone.now(), usuario
                hito.save(update_fields=['cumplido_en', 'cumplido_por'])
        return hito

    def deshacer_ultimo_hito(self):
        """(finalizado, hito): A6, finalizado no se deshace; hito es el deshecho (None si no había ninguno)."""
        with transaction.atomic():
            actual = Proyecto.objects.select_for_update().get(pk=self.pk)  # lee finalizado_en ya bloqueado
            if actual.finalizado:
                return True, None
            hito = self.hitos.filter(cumplido_en__isnull=False).order_by('-orden').first()
            if hito:
                hito.cumplido_en = hito.cumplido_por = None
                hito.save(update_fields=['cumplido_en', 'cumplido_por'])
        return False, hito

    def guardar_hitos(self, formset, revision_nombre):
        """Guarda un HitoFormSet ya válido; la Revisión solo cambia de nombre (A2)."""
        with transaction.atomic():
            Proyecto.objects.select_for_update().get(pk=self.pk)
            formset.guardar()
            self.hitos.filter(es_revision=True).update(nombre=revision_nombre)

    def revision_por_responder(self):
        """A5: la Revisión, si todos los hitos anteriores están cumplidos y el proyecto no está finalizado."""
        if self.finalizado:
            return None
        hitos = list(self.hitos.all())
        revision = next((h for h in hitos if h.es_revision), None)
        if revision and all(h.cumplido for h in hitos if not h.es_revision):
            return revision
        return None


class EstadoArchivo(models.TextChoices):
    PENDIENTE = 'pendiente', 'Pendiente'
    DISPONIBLE = 'disponible', 'Disponible'


class Carpeta(models.Model):
    """Carpeta virtual de un proyecto: vive solo en la base de datos, nunca en el Space.
    Puede estar dentro de otra carpeta del mismo proyecto (docs/12, C1); `padre=None` es la raíz."""

    id = _uuid_pk()
    proyecto = models.ForeignKey(Proyecto, on_delete=models.CASCADE, related_name='carpetas')
    # CASCADE solo como red al borrar el proyecto: eliminar_carpeta sube el contenido antes de borrar (C4)
    padre = models.ForeignKey('self', on_delete=models.CASCADE, null=True, blank=True, related_name='subcarpetas')
    nombre = models.CharField(max_length=100)
    creado_en = models.DateTimeField(auto_now_add=True)
    creado_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='carpetas_creadas')
    # docs/13 P2: en la Papelera, con sus subcarpetas y archivos (misma hora: se restauran juntos)
    eliminado_en = models.DateTimeField(null=True, blank=True)
    eliminado_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
                                      related_name='carpetas_eliminadas')

    class Meta:
        verbose_name = 'carpeta'
        verbose_name_plural = 'carpetas'
        ordering = ['nombre']
        constraints = [
            # C2: único por lugar sin distinguir mayúsculas; la raíz aparte porque NULL != NULL.
            # Las de la Papelera no cuentan: se puede crear otra «Planos» mientras la vieja espera ahí
            models.UniqueConstraint(Lower('nombre'), 'padre', condition=Q(eliminado_en__isnull=True),
                                    name='carpeta_unica_en_padre'),
            models.UniqueConstraint(Lower('nombre'), 'proyecto', condition=Q(padre__isnull=True, eliminado_en__isnull=True),
                                    name='carpeta_unica_en_raiz'),
        ]

    def __str__(self):
        return f'{self.proyecto.nombre} - {self.nombre}'


class EstadoModificacion(models.TextChoices):
    PENDIENTE = 'pendiente', 'Pendiente'
    APROBADA = 'aprobada', 'Aprobada'
    RECHAZADA = 'rechazada', 'Rechazada'


class Modificacion(models.Model):  # M1, M9: sin límite por proyecto
    id = _uuid_pk()
    proyecto = models.ForeignKey(Proyecto, on_delete=models.CASCADE, related_name='modificaciones')
    titulo = models.CharField(max_length=200)
    descripcion = models.TextField()
    creada_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='modificaciones_creadas')
    creada_en = models.DateTimeField(auto_now_add=True)
    enviada_en = models.DateTimeField(null=True, blank=True)  # M1: null = borrador
    estado = models.CharField(max_length=10, choices=EstadoModificacion.choices, default=EstadoModificacion.PENDIENTE)
    respondida_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
                                       related_name='modificaciones_respondidas')
    respondida_en = models.DateTimeField(null=True, blank=True)
    motivo_rechazo = models.TextField(blank=True)  # motivo al rechazar o comentario opcional al aprobar
    ip = models.GenericIPAddressField(null=True, blank=True)
    correos_enviados = models.PositiveSmallIntegerField(default=0)  # M6
    ultimo_correo_en = models.DateTimeField(null=True, blank=True)
    # PC17, PC18: la que viene del ERP; origen_erp evita crearla dos veces, creada_por_nombre es quien la envió allá
    origen_erp = models.CharField(max_length=100, null=True, blank=True, unique=True)
    creada_por_nombre = models.CharField(max_length=200, blank=True, default='')

    class Meta:
        verbose_name = 'modificación'
        verbose_name_plural = 'modificaciones'
        ordering = ['-creada_en']

    def __str__(self):
        return f'{self.proyecto.nombre} - {self.titulo}'

    def adjuntos_disponibles(self):
        return self.adjuntos.filter(estado=EstadoArchivo.DISPONIBLE, eliminado_en__isnull=True)


class Archivo(models.Model):
    """Un archivo del Space. Nunca se borra de verdad: se marca con `eliminado_en`."""

    id = _uuid_pk()
    proyecto = models.ForeignKey(Proyecto, on_delete=models.PROTECT, related_name='archivos')
    carpeta = models.ForeignKey(Carpeta, on_delete=models.SET_NULL, null=True, blank=True, related_name='archivos')
    nombre_original = models.CharField(max_length=255)
    clave_space = models.CharField(max_length=512, unique=True)
    tamano = models.PositiveBigIntegerField('tamaño (bytes)')
    tipo = models.CharField(max_length=100)
    subido_por = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='archivos_subidos')
    estado = models.CharField(max_length=10, choices=EstadoArchivo.choices, default=EstadoArchivo.PENDIENTE)
    subido_en = models.DateTimeField(auto_now_add=True)
    eliminado_en = models.DateTimeField(null=True, blank=True)
    eliminado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name='archivos_eliminados'
    )
    modificacion = models.ForeignKey(Modificacion, on_delete=models.SET_NULL, null=True, blank=True, related_name='adjuntos')  # M1

    class Meta:
        ordering = ['-subido_en']

    def __str__(self):
        return self.nombre_original


class DescargaLog(models.Model):
    id = _uuid_pk()
    usuario = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='descargas')
    archivo = models.ForeignKey(Archivo, on_delete=models.PROTECT, related_name='descargas')
    fecha = models.DateTimeField(auto_now_add=True)
    ip = models.GenericIPAddressField(null=True, blank=True)

    class Meta:
        verbose_name = 'descarga'
        ordering = ['-fecha']

    def __str__(self):
        return f'{self.usuario} descargó {self.archivo}'


class Hito(models.Model):
    id = _uuid_pk()
    proyecto = models.ForeignKey(Proyecto, on_delete=models.CASCADE, related_name='hitos')
    orden = models.PositiveSmallIntegerField()
    nombre = models.CharField(max_length=200)
    cumplido_en = models.DateTimeField(null=True, blank=True)
    cumplido_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name='hitos_cumplidos'
    )
    es_revision = models.BooleanField(default=False)  # A2: una por proyecto, siempre la última

    class Meta:
        verbose_name = 'hito'
        verbose_name_plural = 'hitos'
        ordering = ['orden']
        unique_together = [('proyecto', 'orden')]
        constraints = [models.UniqueConstraint(
            fields=['proyecto'], condition=models.Q(es_revision=True), name='una_revision_por_proyecto')]

    @property
    def cumplido(self):
        return self.cumplido_en is not None

    def __str__(self):
        return f'{self.proyecto.nombre} - {self.orden}. {self.nombre}'


class RechazoRevision(models.Model):  # A5: los rechazos no se borran
    id = _uuid_pk()
    proyecto = models.ForeignKey(Proyecto, on_delete=models.CASCADE, related_name='rechazos_revision')
    usuario = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='rechazos_revision')
    motivo = models.TextField()
    fecha = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'rechazo de la Revisión'
        verbose_name_plural = 'rechazos de la Revisión'
        ordering = ['-fecha']

    def __str__(self):
        return f'{self.proyecto.nombre} - rechazo ({self.usuario})'


class Accion(models.TextChoices):
    PROYECTO_PAPELERA = 'proyecto_papelera', 'Envió el proyecto a la Papelera'
    PROYECTO_RESTAURADO = 'proyecto_restaurado', 'Restauró el proyecto'
    PROYECTO_BORRADO = 'proyecto_borrado', 'Eliminó el proyecto definitivamente'
    EMPRESA_BORRADA = 'empresa_borrada', 'Eliminó la empresa'
    ARCHIVO_PAPELERA = 'archivo_papelera', 'Envió el archivo a la Papelera'
    ARCHIVO_RESTAURADO = 'archivo_restaurado', 'Restauró el archivo'
    CARPETA_PAPELERA = 'carpeta_papelera', 'Envió la carpeta a la Papelera'
    CARPETA_RESTAURADA = 'carpeta_restaurada', 'Restauró la carpeta'
    ERP_PROYECTO_CREADO = 'erp_proyecto_creado', 'Creó el proyecto desde el ERP'
    ERP_PROYECTO_LIGADO = 'erp_proyecto_ligado', 'Ligó el proyecto al ERP'
    ERP_PROYECTO_DESLIGADO = 'erp_proyecto_desligado', 'Desligó el proyecto del ERP'


class RegistroAccion(models.Model):
    """Historial de lo que se elimina y se restaura. Nunca se edita ni se borra: guarda nombres como texto y el
    id del proyecto sin llave, para que sobreviva al borrado definitivo de lo que describe."""

    id = _uuid_pk()
    fecha = models.DateTimeField(auto_now_add=True, db_index=True)
    usuario = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name='+')
    accion = models.CharField(max_length=30, choices=Accion.choices)
    objeto = models.CharField(max_length=300)
    proyecto_pk = models.UUIDField('id del proyecto', null=True, blank=True, db_index=True)
    proyecto_nombre = models.CharField('proyecto', max_length=300, blank=True)  # «Nombre (Empresa)» al momento de la acción
    detalle = models.CharField(max_length=300, blank=True)

    class Meta:
        verbose_name = 'registro del historial'
        verbose_name_plural = 'historial'
        ordering = ['-fecha']

    def __str__(self):
        return f'{self.fecha:%d-%m-%Y %H:%M} {self.usuario} {self.get_accion_display()}: {self.objeto}'


class CertificadoEquipo(models.Model):
    """Certificado de calibración / vigencia de equipos en arriendo (landing /arriendo)."""

    id = models.CharField(max_length=64, primary_key=True)  # slug: 'fluke-1674-fc', etc.
    nombre = models.CharField(max_length=200)
    modelo = models.CharField(max_length=100, blank=True)
    pdf = models.BinaryField(blank=True, default=b'')
    nombre_archivo = models.CharField(max_length=255, blank=True, default='')
    actualizado_en = models.DateTimeField(auto_now=True)
    actualizado_por = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='certificados_actualizados'
    )

    class Meta:
        verbose_name = 'certificado de equipo'
        verbose_name_plural = 'certificados de equipos'
        ordering = ['id']

    def __str__(self):
        return f'{self.nombre} ({self.id})'
