from django.contrib import admin
from django.urls import path, include
from django.contrib.auth.views import LoginView, LogoutView, PasswordResetDoneView

from accounts.views import OlvideContrasenaView
from documentos import api_erp
from documentos.cotizacion import cotizar
from documentos.views import ver_certificado
from gestion.views import CrearContrasenaView

urlpatterns = [
    path('api/erp/', include((api_erp.urlpatterns, 'api_erp'))),  # PC19
    path('', include('documentos.urls')),
    path('login/', LoginView.as_view(template_name='login.html', redirect_authenticated_user=True), name='login'),
    path('logout/', LogoutView.as_view(), name='logout'),
    path('gestion/', include('gestion.urls')),
    path('contrasena/crear/<uidb64>/<token>/', CrearContrasenaView.as_view(), name='crear_contrasena'),
    path('contrasena/olvide/', OlvideContrasenaView.as_view(), name='contrasena_olvide'),
    path(
        'contrasena/olvide/enviado/',
        PasswordResetDoneView.as_view(template_name='registration/password_reset_done.html'),
        name='contrasena_olvide_enviado',
    ),
    path('admin/', admin.site.urls),
    path('cotizar/', cotizar, name='cotizar'),
    path('certificados/<slug:equipo_id>/', ver_certificado, name='ver_certificado_arriendo'),
]
