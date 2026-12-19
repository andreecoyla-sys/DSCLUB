import json
import tempfile
from decimal import Decimal
from io import BytesIO

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image

from .models import Categoria, Pedido, Producto


def _make_image(name='test.png', color=(20, 40, 60, 255)):
    buf = BytesIO()
    img = Image.new('RGBA', (100, 120), color=color)
    img.save(buf, format='PNG')
    buf.seek(0)
    return SimpleUploadedFile(name, buf.read(), content_type='image/png')


@override_settings(
    STORAGES={
        'default': {
            'BACKEND': 'django.core.files.storage.FileSystemStorage',
        },
        'staticfiles': {
            'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage',
        },
    },
    MEDIA_ROOT=tempfile.gettempdir(),
)
class CatalogoSeguridadYFlujoTests(TestCase):
    def setUp(self):
        self.cat = Categoria.objects.create(nombre='POLOS', orden=1)
        self.prod = Producto.objects.create(
            nombre='Polo Boxy Negro',
            categoria=self.cat,
            etiqueta='NEW IN',
            precio=Decimal('89.00'),
            stock=3,
            tallas='S, M, L',
            imagen=_make_image('polo negro.png'),
            activo=True,
        )
        self.prod_inactivo = Producto.objects.create(
            nombre='Polo Oculto',
            categoria=self.cat,
            etiqueta='STOCK',
            precio=Decimal('50.00'),
            stock=5,
            tallas='M',
            imagen=_make_image('oculto.png'),
            activo=False,
        )
        self.staff = User.objects.create_user(
            username='admin_test',
            password='safe-password-123',
            is_staff=True,
        )
        self.normal_user = User.objects.create_user(
            username='cliente_test',
            password='safe-password-123',
            is_staff=False,
        )

    def tearDown(self):
        for prod in Producto.objects.all():
            if prod.imagen:
                prod.imagen.delete(save=False)

    def _post_pedido(self, payload):
        return self.client.post(
            reverse('crear_pedido'),
            data=json.dumps(payload),
            content_type='application/json',
        )

    def test_imagen_se_optimiza_a_webp_con_nombre_seguro(self):
        self.assertTrue(self.prod.imagen.name.endswith('.webp'))
        self.assertNotIn(' ', self.prod.imagen.name)

    def test_inicio_muestra_solo_activos_con_stock(self):
        res = self.client.get(reverse('inicio'))
        self.assertEqual(res.status_code, 200)
        ids = [p['id'] for p in res.context['productos_data']]
        self.assertIn(self.prod.id, ids)
        self.assertNotIn(self.prod_inactivo.id, ids)

    def test_crear_pedido_valido_calcula_precio_desde_bd(self):
        res = self._post_pedido({
            'nombre': 'Carlos Mendoza',
            'telefono': '987654321',
            'entrega': 'Delivery',
            'direccion': 'Av. Ejercito 123',
            'pago': 'YAPE / PLIN',
            'items': [
                {'id': self.prod.id, 'size': 'M', 'qty': 2, 'price': 1.00, 'name': 'Hack'},
            ],
        })
        self.assertEqual(res.status_code, 200)
        data = res.json()
        self.assertTrue(data['ok'])
        self.assertTrue(data['whatsapp_url'].startswith('https://wa.me/'))

        pedido = Pedido.objects.get()
        self.assertEqual(pedido.total, Decimal('178.00'))
        self.assertEqual(pedido.subtotal_prendas, Decimal('178.00'))
        self.assertEqual(pedido.items.first().nombre_producto, 'Polo Boxy Negro')

    def test_crear_pedido_rechaza_producto_inexistente_o_inactivo(self):
        res_missing = self._post_pedido({
            'nombre': 'Cliente',
            'items': [{'id': 99999, 'name': 'Falso', 'price': -50, 'qty': 1}],
        })
        self.assertEqual(res_missing.status_code, 400)
        self.assertEqual(Pedido.objects.count(), 0)

        res_inactive = self._post_pedido({
            'nombre': 'Cliente',
            'items': [{'id': self.prod_inactivo.id, 'qty': 1}],
        })
        self.assertEqual(res_inactive.status_code, 400)
        self.assertEqual(Pedido.objects.count(), 0)

    def test_crear_pedido_suma_stock_entre_tallas(self):
        res = self._post_pedido({
            'nombre': 'Cliente',
            'items': [
                {'id': self.prod.id, 'size': 'S', 'qty': 2},
                {'id': self.prod.id, 'size': 'M', 'qty': 2},
            ],
        })
        self.assertEqual(res.status_code, 400)
        self.assertIn('3 unidades', res.json()['error'])

    def test_crear_pedido_valida_tipos_y_opciones(self):
        self.assertEqual(self._post_pedido(['no', 'es', 'dict']).status_code, 400)
        self.assertEqual(self._post_pedido({'nombre': 'A', 'items': 'bad'}).status_code, 400)
        self.assertEqual(
            self._post_pedido({'nombre': 'A', 'items': [{'id': self.prod.id, 'qty': 'abc'}]}).status_code,
            400,
        )
        self.assertEqual(
            self._post_pedido({'nombre': 'A', 'items': [{'id': self.prod.id, 'qty': True}]}).status_code,
            400,
        )
        self.assertEqual(
            self._post_pedido({
                'nombre': 'A',
                'entrega': 'Teleport',
                'items': [{'id': self.prod.id, 'qty': 1}],
            }).status_code,
            400,
        )
        self.assertEqual(
            self._post_pedido({
                'nombre': 'A',
                'pago': 'CRYPTO',
                'items': [{'id': self.prod.id, 'qty': 1}],
            }).status_code,
            400,
        )

    def test_panel_bloquea_anonimos_y_usuarios_no_staff(self):
        urls = [
            reverse('panel_lista'),
            reverse('panel_pedidos'),
            reverse('panel_categorias'),
            reverse('panel_crear'),
        ]
        for url in urls:
            res = self.client.get(url)
            self.assertEqual(res.status_code, 302)
            self.assertIn('/admin/login/', res['Location'])

        self.client.force_login(self.normal_user)
        for url in urls:
            res = self.client.get(url)
            self.assertEqual(res.status_code, 302)
            self.assertIn('/admin/login/', res['Location'])

    def test_panel_pedidos_renderiza_bandeja_real_para_staff(self):
        self.client.force_login(self.staff)
        res = self.client.get(reverse('panel_pedidos'))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'Bandeja de Pedidos')
        self.assertNotContains(res, 'Inventario de Prendas')

    def test_panel_estado_descuenta_y_devuelve_stock_una_vez(self):
        self.client.force_login(self.staff)
        self._post_pedido({
            'nombre': 'Lucía',
            'items': [{'id': self.prod.id, 'size': 'M', 'qty': 2}],
        })
        pedido = Pedido.objects.get()

        self.client.post(reverse('panel_pedido_estado', args=[pedido.id, 'EMPACADO']))
        self.prod.refresh_from_db()
        self.assertEqual(self.prod.stock, 1)

        # Marcar ENTREGADO no debe volver a descontar
        self.client.post(reverse('panel_pedido_estado', args=[pedido.id, 'ENTREGADO']))
        self.prod.refresh_from_db()
        self.assertEqual(self.prod.stock, 1)

        # Cancelar debe devolver stock
        self.client.post(reverse('panel_pedido_estado', args=[pedido.id, 'CANCELADO']))
        self.prod.refresh_from_db()
        self.assertEqual(self.prod.stock, 3)

    def test_panel_stock_rapido_y_eliminar_requieren_post_y_evitan_open_redirect(self):
        self.client.force_login(self.staff)
        url_stock = reverse('panel_stock_rapido', args=[self.prod.id, 'sumar'])
        url_del = reverse('panel_eliminar', args=[self.prod.id])

        self.assertEqual(self.client.get(url_stock).status_code, 405)
        self.assertEqual(self.client.get(url_del).status_code, 405)

        res = self.client.post(url_stock, HTTP_REFERER='https://evil.example/phish')
        self.assertEqual(res.status_code, 302)
        self.assertEqual(res['Location'], reverse('panel_lista'))
        self.prod.refresh_from_db()
        self.assertEqual(self.prod.stock, 4)

    def test_panel_editar_conserva_imagen_si_nueva_es_invalida(self):
        self.client.force_login(self.staff)
        imagen_original = self.prod.imagen.name
        bad_file = SimpleUploadedFile('fake.png', b'not an image', content_type='image/png')

        res = self.client.post(reverse('panel_editar', args=[self.prod.id]), {
            'nombre': 'Polo Boxy Negro',
            'categoria': self.cat.id,
            'etiqueta': 'NEW IN',
            'precio': '89.00',
            'stock': '3',
            'tallas': ['S', 'M', 'L'],
            'activo': 'on',
            'imagen': bad_file,
        })
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'no es una imagen válida')
        self.prod.refresh_from_db()
        self.assertEqual(self.prod.imagen.name, imagen_original)
        self.assertTrue(self.prod.imagen.storage.exists(imagen_original))
