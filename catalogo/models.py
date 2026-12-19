import os
import re
import uuid
from decimal import Decimal
from io import BytesIO
from django.core.files.base import ContentFile
from django.db import models
from django.utils.text import slugify
from PIL import Image, ImageOps, UnidentifiedImageError


class Categoria(models.Model):
    nombre = models.CharField(max_length=50, unique=True)
    orden = models.PositiveIntegerField(default=0)
    activa = models.BooleanField(default=True)

    class Meta:
        ordering = ['orden', 'nombre']
        verbose_name = 'Categoría'
        verbose_name_plural = 'Categorías'

    def save(self, *args, **kwargs):
        self.nombre = self.nombre.strip().upper()
        super().save(*args, **kwargs)

    def __str__(self):
        return self.nombre


class Producto(models.Model):
    ETIQUETAS = [
        ('NEW IN', 'New In'),
        ('STOCK', 'Stock'),
        ('OFERTA', 'Oferta'),
        ('AGOTADO', 'Agotado'),
    ]

    nombre = models.CharField(max_length=150)
    categoria = models.ForeignKey(
        Categoria,
        on_delete=models.PROTECT,
        related_name='productos'
    )
    etiqueta = models.CharField(max_length=20, choices=ETIQUETAS, default='NEW IN')
    precio = models.DecimalField(max_digits=8, decimal_places=2)
    precio_anterior = models.DecimalField(max_digits=8, decimal_places=2, null=True, blank=True)
    stock = models.PositiveIntegerField(default=1)
    tallas = models.CharField(
        max_length=50,
        default='S, M, L',
        help_text='Separa las tallas por coma. Ej: S, M, L o 30, 32, 34'
    )
    imagen = models.ImageField(upload_to='prendas/')
    descripcion = models.TextField(blank=True)
    activo = models.BooleanField(default=True, verbose_name='Visible en catálogo')
    creado = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-creado']
        verbose_name = 'Prenda'
        verbose_name_plural = 'Prendas'

    def __str__(self):
        return f"{self.nombre} ({self.categoria.nombre})"

    def lista_tallas(self):
        return [t.strip().upper() for t in self.tallas.split(',') if t.strip()]

    def save(self, *args, **kwargs):
        imagen_vieja = None
        update_fields = kwargs.get('update_fields')
        procesar_imagen = update_fields is None or 'imagen' in update_fields
        es_nueva_imagen = procesar_imagen

        if procesar_imagen and self.pk:
            try:
                anterior = Producto.objects.only('imagen').get(pk=self.pk)
                if anterior.imagen == self.imagen:
                    es_nueva_imagen = False
                else:
                    imagen_vieja = anterior.imagen
            except Producto.DoesNotExist:
                pass

        if procesar_imagen and self.imagen and es_nueva_imagen:
            try:
                img = Image.open(self.imagen)
                img = ImageOps.exif_transpose(img)
                img.load()
            except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
                raise ValueError('El archivo subido no es una imagen válida o está dañado.') from exc

            # Conservar transparencia (RGBA) en lugar de pintar fondo blanco
            if img.mode in ('RGBA', 'LA', 'P'):
                img = img.convert('RGBA')
            elif img.mode != 'RGB':
                img = img.convert('RGB')

            img.thumbnail((1000, 1000), Image.Resampling.LANCZOS)

            buffer = BytesIO()
            img.save(buffer, format='WEBP', quality=82, method=4)
            buffer.seek(0)

            nombre_raw = os.path.splitext(os.path.basename(self.imagen.name))[0]
            nombre_base = slugify(nombre_raw)[:60] or 'prenda'
            nuevo_nombre = f"{nombre_base}-{uuid.uuid4().hex[:8]}.webp"
            self.imagen.save(nuevo_nombre, ContentFile(buffer.read()), save=False)

        super().save(*args, **kwargs)

        if imagen_vieja and imagen_vieja.name != self.imagen.name:
            imagen_vieja.delete(save=False)

    def delete(self, *args, **kwargs):
        imagen = self.imagen
        super().delete(*args, **kwargs)
        if imagen:
            imagen.delete(save=False)


class Pedido(models.Model):
    ESTADOS = [
        ('PENDIENTE', 'Pendiente'),
        ('EMPACADO', 'Listo / Empacado'),
        ('ENTREGADO', 'Entregado'),
        ('CANCELADO', 'Cancelado'),
    ]

    METODOS_PAGO = [
        ('YAPE / PLIN', 'Yape / Plin'),
        ('TRANSFERENCIA', 'Transferencia'),
        ('CONTRAENTREGA', 'Contraentrega / Efectivo'),
    ]

    cliente_nombre = models.CharField(max_length=120)
    cliente_telefono = models.CharField(max_length=30, blank=True)
    tipo_entrega = models.CharField(max_length=40, default='Delivery')
    direccion = models.TextField(blank=True)
    metodo_pago = models.CharField(max_length=30, choices=METODOS_PAGO, default='YAPE / PLIN')
    notas = models.TextField(blank=True)
    costo_envio = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    total = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    pagado = models.BooleanField(default=False)
    estado = models.CharField(max_length=20, choices=ESTADOS, default='PENDIENTE')
    stock_descontado = models.BooleanField(default=False)
    creado = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-creado']
        verbose_name = 'Pedido'
        verbose_name_plural = 'Pedidos'

    @property
    def codigo(self):
        return f"DS-{self.id:04d}"

    @property
    def subtotal_prendas(self):
        return max(Decimal('0.00'), self.total - self.costo_envio)

    @property
    def whatsapp_link(self):
        digitos = re.sub(r'\D', '', self.cliente_telefono or '')
        if not digitos:
            return ''
        if len(digitos) == 9:
            digitos = '51' + digitos
        return f"https://wa.me/{digitos}"

    def __str__(self):
        return f"{self.codigo} - {self.cliente_nombre}"


class DetallePedido(models.Model):
    pedido = models.ForeignKey(Pedido, on_delete=models.CASCADE, related_name='items')
    producto = models.ForeignKey(Producto, on_delete=models.SET_NULL, null=True, blank=True)
    nombre_producto = models.CharField(max_length=150)
    talla = models.CharField(max_length=20)
    cantidad = models.PositiveIntegerField(default=1)
    precio_unitario = models.DecimalField(max_digits=8, decimal_places=2)

    @property
    def subtotal(self):
        return self.cantidad * self.precio_unitario

    def __str__(self):
        return f"{self.cantidad}x {self.nombre_producto} ({self.talla})"