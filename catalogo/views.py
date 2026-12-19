import json
from collections import defaultdict
from urllib.parse import quote
from decimal import Decimal, InvalidOperation
from django.http import JsonResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import user_passes_test
from django.contrib import messages
from django.db import transaction
from django.db.models import Sum
from django.db.models.deletion import ProtectedError
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST
from .models import Producto, Categoria, Pedido, DetallePedido

TALLAS_BASE = ['16', 'S', 'M', 'L', 'XL', '30', '32', '34', 'ÚNICA']
WHATSAPP_TIENDA = '51987532146'

TARIFA_DELIVERY = Decimal('0.00')
TARIFA_PROVINCIA = Decimal('0.00')

MAX_ITEMS_PEDIDO = 50
MAX_QTY_POR_ITEM = 99
MAX_UPLOAD_SIZE_BYTES = 15 * 1024 * 1024

ENTREGAS_VALIDAS = {'Delivery', 'Recojo en tienda', 'Envío provincia'}
METODOS_PAGO_VALIDOS = {k for k, _ in Pedido.METODOS_PAGO}
ETIQUETAS_VALIDAS = {k for k, _ in Producto.ETIQUETAS}
ESTADOS_FILTRO_VALIDOS = {'ACTIVOS', 'ALL', 'PENDIENTE', 'EMPACADO', 'ENTREGADO', 'CANCELADO'}

panel_required = user_passes_test(
    lambda u: u.is_active and u.is_staff,
    login_url='/admin/login/',
)


def _safe_referer(request, fallback):
    referer = request.META.get('HTTP_REFERER', '')
    if referer and url_has_allowed_host_and_scheme(
        url=referer,
        allowed_hosts={request.get_host()},
        require_https=request.is_secure(),
    ):
        return referer
    return fallback


def _clean_str(value, max_len):
    if not isinstance(value, str):
        return ''
    return value.strip()[:max_len]


def _parse_int(value):
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _parse_decimal(raw):
    if raw is None:
        return None
    try:
        val = Decimal(str(raw).strip().replace(',', '.'))
    except (InvalidOperation, ValueError):
        return None
    if not val.is_finite():
        return None
    return val


def asegurar_categorias_base():
    if not Categoria.objects.exists():
        for i, nombre in enumerate(['POLOS', 'SHORES', 'BUSOS', 'POLERAS', 'JEAN'], start=1):
            Categoria.objects.create(nombre=nombre, orden=i)


def _combinar_tallas(tallas_check, tallas_extra_raw):
    resultado = []
    for t in tallas_check:
        t_clean = t.strip().upper()
        if t_clean and t_clean not in resultado:
            resultado.append(t_clean)
    if tallas_extra_raw:
        for t in tallas_extra_raw.split(','):
            t_clean = t.strip().upper()
            if t_clean and t_clean not in resultado:
                resultado.append(t_clean)
    return (', '.join(resultado) if resultado else 'ÚNICA')[:50]


def inicio(request):
    asegurar_categorias_base()
    categorias = Categoria.objects.filter(activa=True)
    productos = Producto.objects.select_related('categoria').filter(
        activo=True,
        stock__gt=0,
        categoria__activa=True
    ).only(
        'id', 'etiqueta', 'nombre', 'precio', 'precio_anterior',
        'stock', 'tallas', 'imagen', 'descripcion', 'categoria__nombre'
    )

    tallas_en_stock = []
    data = []
    for p in productos:
        lista_t = p.lista_tallas()
        for t in lista_t:
            if t and t not in tallas_en_stock:
                tallas_en_stock.append(t)
        data.append({
            'id': p.id,
            'tag': p.etiqueta,
            'category': p.categoria.nombre,
            'name': p.nombre,
            'price': float(p.precio),
            'old_price': float(p.precio_anterior) if p.precio_anterior else None,
            'stock': p.stock,
            'sizes': lista_t,
            'image': p.imagen.url if p.imagen else '',
            'description': p.descripcion,
        })

    tallas_filtro = [t for t in TALLAS_BASE if t in tallas_en_stock] + [
        t for t in tallas_en_stock if t not in TALLAS_BASE
    ]

    return render(request, 'catalogo/index.html', {
        'productos_data': data,
        'categorias': categorias,
        'tallas_filtro': tallas_filtro,
        'tarifa_delivery': float(TARIFA_DELIVERY),
        'tarifa_provincia': float(TARIFA_PROVINCIA),
    })


@require_POST
def crear_pedido(request):
    try:
        payload = json.loads(request.body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse({'ok': False, 'error': 'Datos inválidos'}, status=400)

    if not isinstance(payload, dict):
        return JsonResponse({'ok': False, 'error': 'Datos inválidos'}, status=400)

    cliente_nombre = _clean_str(payload.get('nombre', ''), 120)
    cliente_telefono = _clean_str(payload.get('telefono', ''), 30)
    tipo_entrega = _clean_str(payload.get('entrega', 'Delivery'), 40) or 'Delivery'
    direccion = _clean_str(payload.get('direccion', ''), 300)
    provincia = _clean_str(payload.get('provincia', ''), 120)
    agencia = _clean_str(payload.get('agencia', ''), 60)
    dni = _clean_str(payload.get('dni', ''), 15)
    metodo_pago = _clean_str(payload.get('pago', 'YAPE / PLIN'), 30) or 'YAPE / PLIN'
    notas = _clean_str(payload.get('notas', ''), 500)
    items = payload.get('items', [])

    if not cliente_nombre:
        return JsonResponse({'ok': False, 'error': 'Por favor ingresa tu nombre.'}, status=400)
    if not isinstance(items, list) or not items:
        return JsonResponse({'ok': False, 'error': 'Tu carrito está vacío.'}, status=400)
    if len(items) > MAX_ITEMS_PEDIDO:
        return JsonResponse({'ok': False, 'error': 'Demasiadas prendas en un solo pedido.'}, status=400)
    if tipo_entrega not in ENTREGAS_VALIDAS:
        return JsonResponse({'ok': False, 'error': 'Tipo de entrega inválido.'}, status=400)
    if metodo_pago not in METODOS_PAGO_VALIDOS:
        return JsonResponse({'ok': False, 'error': 'Método de pago inválido.'}, status=400)

    if tipo_entrega == 'Envío provincia':
        costo_envio = TARIFA_PROVINCIA
        partes_prov = []
        if provincia:
            partes_prov.append(f"Destino: {provincia}")
        if agencia:
            partes_prov.append(f"Agencia: {agencia}")
        if dni:
            partes_prov.append(f"DNI: {dni}")
        destino_final = " | ".join(partes_prov)
    elif tipo_entrega == 'Recojo en tienda':
        costo_envio = Decimal('0.00')
        destino_final = ""
    else:
        costo_envio = TARIFA_DELIVERY
        destino_final = direccion

    parsed_items = []
    product_ids = set()
    for item in items:
        if not isinstance(item, dict):
            return JsonResponse({'ok': False, 'error': 'Formato de prenda inválido.'}, status=400)

        prod_id = _parse_int(item.get('id'))
        cantidad = _parse_int(item.get('qty', 1))
        if prod_id is None or prod_id <= 0:
            return JsonResponse({
                'ok': False,
                'error': 'Una de las prendas de tu carrito ya no está disponible.'
            }, status=400)
        if cantidad is None or cantidad < 1 or cantidad > MAX_QTY_POR_ITEM:
            return JsonResponse({'ok': False, 'error': 'Cantidad inválida en el carrito.'}, status=400)

        talla = _clean_str(item.get('size', 'ÚNICA'), 20).upper() or 'ÚNICA'
        parsed_items.append((prod_id, talla, cantidad))
        product_ids.add(prod_id)

    with transaction.atomic():
        productos_map = {
            p.id: p
            for p in Producto.objects.select_for_update()
            .filter(pk__in=sorted(product_ids), activo=True)
        }

        items_validados = []
        cantidades_por_producto = defaultdict(int)
        for prod_id, talla, cantidad in parsed_items:
            prod = productos_map.get(prod_id)
            if not prod:
                return JsonResponse({
                    'ok': False,
                    'error': 'Una de las prendas de tu carrito ya no está disponible. Actualiza la página.'
                }, status=400)

            if prod.stock <= 0:
                return JsonResponse({
                    'ok': False,
                    'error': f'Lo sentimos, "{prod.nombre}" acaba de agotarse.'
                }, status=400)

            cantidades_por_producto[prod.id] += cantidad
            if cantidades_por_producto[prod.id] > prod.stock:
                return JsonResponse({
                    'ok': False,
                    'error': f'Solo quedan {prod.stock} unidades disponibles de "{prod.nombre}".'
                }, status=400)

            items_validados.append((prod, prod.nombre, talla, cantidad, prod.precio))

        pedido = Pedido.objects.create(
            cliente_nombre=cliente_nombre,
            cliente_telefono=cliente_telefono,
            tipo_entrega=tipo_entrega,
            direccion=destino_final,
            metodo_pago=metodo_pago,
            notas=notas,
            costo_envio=costo_envio,
        )

        subtotal_prendas = Decimal('0.00')
        lineas_wpp = []

        for prod, nombre_prod, talla, cantidad, precio_unit in items_validados:
            subtotal = precio_unit * cantidad
            subtotal_prendas += subtotal

            DetallePedido.objects.create(
                pedido=pedido,
                producto=prod,
                nombre_producto=nombre_prod,
                talla=talla,
                cantidad=cantidad,
                precio_unitario=precio_unit,
            )

            lineas_wpp.append(f"• {cantidad}x {nombre_prod} | Talla: {talla} — S/ {subtotal:.2f}")

        total_final = subtotal_prendas + costo_envio
        pedido.total = total_final
        pedido.save(update_fields=['total'])

    detalle_texto = "\n".join(lineas_wpp)
    bloque_tel = f"\n*Teléfono:* {cliente_telefono}" if cliente_telefono else ""
    bloque_notas = f"\n*Notas:* {notas}" if notas else ""

    if tipo_entrega == 'Envío provincia':
        bloque_destino = ""
        if provincia:
            bloque_destino += f"\n*Provincia / Destino:* {provincia}"
        if agencia:
            bloque_destino += f"\n*Agencia:* {agencia}"
        if dni:
            bloque_destino += f"\n*DNI Destinatario:* {dni}"
    elif destino_final:
        bloque_destino = f"\n*Dirección / Referencia:* {destino_final}"
    else:
        bloque_destino = ""

    if tipo_entrega == 'Recojo en tienda':
        texto_envio = "Sin costo"
    elif costo_envio > 0:
        texto_envio = f"S/ {costo_envio:.2f}"
    else:
        texto_envio = "A coordinar"

    aviso_comprobante = (
        "\n\n_Adjunto mi captura de pago aquí abajo para confirmar mi envío:_"
        if metodo_pago in {'YAPE / PLIN', 'TRANSFERENCIA'}
        else ""
    )

    mensaje = (
        f"*NUEVO PEDIDO DSCLUB ({pedido.codigo})*\n"
        f"--------------------------------\n"
        f"*Cliente:* {cliente_nombre}{bloque_tel}\n"
        f"*Entrega:* {tipo_entrega}{bloque_destino}\n"
        f"*Método de pago:* {metodo_pago}{bloque_notas}\n"
        f"--------------------------------\n"
        f"*PRENDAS:*\n"
        f"{detalle_texto}\n"
        f"--------------------------------\n"
        f"*Envío:* {texto_envio}\n"
        f"*TOTAL PRENDAS: S/ {total_final:.2f}*"
        f"{aviso_comprobante}"
    )

    whatsapp_url = f"https://wa.me/{WHATSAPP_TIENDA}?text={quote(mensaje)}"

    return JsonResponse({
        'ok': True,
        'codigo': pedido.codigo,
        'whatsapp_url': whatsapp_url,
    })


@panel_required
def panel_lista(request):
    asegurar_categorias_base()
    cat_id = request.GET.get('cat', 'ALL')
    productos = Producto.objects.select_related('categoria').all()
    if cat_id != 'ALL' and cat_id.isdigit():
        productos = productos.filter(categoria_id=int(cat_id))

    return render(request, 'catalogo/panel_lista.html', {
        'productos': productos,
        'categoria_actual': cat_id,
        'categorias': Categoria.objects.all(),
        'total_activos': Producto.objects.filter(activo=True, stock__gt=0).count(),
        'total_prendas': Producto.objects.count(),
        'pedidos_pendientes': Pedido.objects.filter(estado__in=['PENDIENTE', 'EMPACADO']).count(),
    })


@panel_required
def panel_pedidos(request):
    estado = request.GET.get('estado', 'ACTIVOS')
    if estado not in ESTADOS_FILTRO_VALIDOS:
        estado = 'ACTIVOS'
    pedidos = Pedido.objects.prefetch_related('items').all()

    if estado == 'ACTIVOS':
        pedidos = pedidos.filter(estado__in=['PENDIENTE', 'EMPACADO'])
    elif estado != 'ALL':
        pedidos = pedidos.filter(estado=estado)

    ingresos_cobrados = Pedido.objects.filter(pagado=True).exclude(estado='CANCELADO').aggregate(
        total=Sum('total')
    )['total'] or Decimal('0.00')

    return render(request, 'catalogo/panel_pedidos.html', {
        'pedidos': pedidos,
        'estado_actual': estado,
        'activos_count': Pedido.objects.filter(estado__in=['PENDIENTE', 'EMPACADO']).count(),
        'pendientes_count': Pedido.objects.filter(estado='PENDIENTE').count(),
        'empacados_count': Pedido.objects.filter(estado='EMPACADO').count(),
        'entregados_count': Pedido.objects.filter(estado='ENTREGADO').count(),
        'cancelados_count': Pedido.objects.filter(estado='CANCELADO').count(),
        'ingresos_cobrados': ingresos_cobrados,
    })


@panel_required
@require_POST
def panel_pedido_pago(request, pk):
    pedido = get_object_or_404(Pedido, pk=pk)
    pedido.pagado = not pedido.pagado
    pedido.save(update_fields=['pagado'])
    estado_txt = "PAGADO (Verificado)" if pedido.pagado else "POR VERIFICAR"
    messages.success(request, f'Pago de {pedido.codigo} marcado como {estado_txt}.')
    return redirect(_safe_referer(request, 'panel_pedidos'))


@panel_required
@require_POST
def panel_pedido_estado(request, pk, nuevo_estado):
    next_url = _safe_referer(request, 'panel_pedidos')

    if nuevo_estado == 'ELIMINAR':
        pedido = get_object_or_404(Pedido, pk=pk)
        codigo = pedido.codigo
        pedido.delete()
        messages.success(request, f'Pedido {codigo} eliminado del historial.')
        return redirect(next_url)

    estados_validos = {'PENDIENTE', 'EMPACADO', 'ENTREGADO', 'CANCELADO'}

    if nuevo_estado in estados_validos:
        with transaction.atomic():
            pedido = get_object_or_404(Pedido.objects.select_for_update(), pk=pk)

            if nuevo_estado in {'EMPACADO', 'ENTREGADO'} and not pedido.stock_descontado:
                for item in pedido.items.select_related('producto').all():
                    if item.producto:
                        prod = Producto.objects.select_for_update().get(pk=item.producto_id)
                        prod.stock = max(0, prod.stock - item.cantidad)
                        prod.save(update_fields=['stock'])
                pedido.stock_descontado = True

            elif nuevo_estado == 'CANCELADO' and pedido.stock_descontado:
                for item in pedido.items.select_related('producto').all():
                    if item.producto:
                        prod = Producto.objects.select_for_update().get(pk=item.producto_id)
                        prod.stock += item.cantidad
                        prod.save(update_fields=['stock'])
                pedido.stock_descontado = False

            pedido.estado = nuevo_estado
            pedido.save(update_fields=['estado', 'stock_descontado'])
            messages.success(request, f'Pedido {pedido.codigo} actualizado a {pedido.get_estado_display()}.')

    return redirect(next_url)


@panel_required
def panel_categorias(request):
    asegurar_categorias_base()
    if request.method == 'POST':
        accion = request.POST.get('accion', 'crear')
        if accion == 'crear':
            nombre = request.POST.get('nombre', '').strip().upper()[:50]
            if not nombre:
                messages.error(request, 'Escribe el nombre de la categoría.')
            elif Categoria.objects.filter(nombre=nombre).exists():
                messages.error(request, f'La categoría "{nombre}" ya existe.')
            else:
                ultimo_orden = Categoria.objects.count() + 1
                Categoria.objects.create(nombre=nombre, orden=ultimo_orden)
                messages.success(request, f'Categoría "{nombre}" agregada.')
        elif accion == 'eliminar':
            cat = get_object_or_404(Categoria, pk=request.POST.get('cat_id'))
            try:
                nombre = cat.nombre
                cat.delete()
                messages.success(request, f'Categoría "{nombre}" eliminada.')
            except ProtectedError:
                messages.error(request, f'No puedes borrar "{cat.nombre}" porque tiene prendas asignadas. Cámbialas de categoría primero.')
        return redirect('panel_categorias')

    return render(request, 'catalogo/panel_categorias.html', {
        'categorias': Categoria.objects.all(),
    })


@panel_required
def panel_crear(request):
    asegurar_categorias_base()
    categorias = Categoria.objects.all()

    if request.method == 'POST':
        nombre = request.POST.get('nombre', '').strip()[:150]
        categoria_id = _parse_int(request.POST.get('categoria'))
        etiqueta = request.POST.get('etiqueta', 'NEW IN')
        if etiqueta not in ETIQUETAS_VALIDAS:
            etiqueta = 'NEW IN'
        precio = _parse_decimal(request.POST.get('precio', ''))
        precio_ant_raw = request.POST.get('precio_anterior', '').strip()
        stock = _parse_int(request.POST.get('stock', 1) or 0)
        tallas_sel = request.POST.getlist('tallas')
        tallas_extra = request.POST.get('tallas_personalizadas', '')
        descripcion = request.POST.get('descripcion', '').strip()
        activo = request.POST.get('activo') == 'on'
        imagen = request.FILES.get('imagen')

        precio_anterior = None
        precio_anterior_invalido = False
        if precio_ant_raw:
            precio_anterior = _parse_decimal(precio_ant_raw)
            if precio_anterior is None or precio_anterior < 0:
                precio_anterior_invalido = True

        categoria_obj = Categoria.objects.filter(pk=categoria_id).first() if categoria_id else None

        if not nombre or not imagen or not categoria_obj:
            messages.error(request, 'El nombre, categoría y foto de la prenda son obligatorios.')
        elif imagen.size > MAX_UPLOAD_SIZE_BYTES:
            messages.error(request, 'La foto supera el tamaño máximo permitido (15 MB).')
        elif precio is None or precio < 0:
            messages.error(request, 'Ingresa un precio válido.')
        elif precio_anterior_invalido:
            messages.error(request, 'Ingresa un precio anterior válido.')
        elif stock is None or stock < 0:
            messages.error(request, 'Ingresa un stock válido.')
        else:
            try:
                Producto.objects.create(
                    nombre=nombre,
                    categoria=categoria_obj,
                    etiqueta=etiqueta,
                    precio=precio,
                    precio_anterior=precio_anterior,
                    stock=stock,
                    tallas=_combinar_tallas(tallas_sel, tallas_extra),
                    imagen=imagen,
                    descripcion=descripcion,
                    activo=activo,
                )
            except ValueError as exc:
                messages.error(request, str(exc))
            else:
                messages.success(request, f'Prenda "{nombre}" publicada en el catálogo.')
                return redirect('panel_lista')

    return render(request, 'catalogo/panel_form.html', {
        'producto': None,
        'categorias': categorias,
        'etiquetas': Producto.ETIQUETAS,
        'tallas_disponibles': TALLAS_BASE,
        'tallas_marcadas': ['S', 'M', 'L'],
        'tallas_personalizadas': '',
    })


@panel_required
def panel_editar(request, pk):
    producto = get_object_or_404(Producto, pk=pk)
    categorias = Categoria.objects.all()

    if request.method == 'POST':
        nombre = request.POST.get('nombre', producto.nombre).strip()[:150]
        cat_id = _parse_int(request.POST.get('categoria'))
        etiqueta = request.POST.get('etiqueta', producto.etiqueta)
        if etiqueta not in ETIQUETAS_VALIDAS:
            etiqueta = producto.etiqueta
        stock = _parse_int(request.POST.get('stock', producto.stock) or 0)
        tallas_sel = request.POST.getlist('tallas')
        tallas_extra = request.POST.get('tallas_personalizadas', '')
        descripcion = request.POST.get('descripcion', '').strip()
        activo = request.POST.get('activo') == 'on'

        precio = _parse_decimal(request.POST.get('precio', str(producto.precio)))
        precio_ant_raw = request.POST.get('precio_anterior', '').strip()
        precio_anterior = None
        precio_anterior_invalido = False
        if precio_ant_raw:
            precio_anterior = _parse_decimal(precio_ant_raw)
            if precio_anterior is None or precio_anterior < 0:
                precio_anterior_invalido = True

        nueva_imagen = request.FILES.get('imagen')
        categoria_obj = Categoria.objects.filter(pk=cat_id).first() if cat_id else None

        if not nombre:
            messages.error(request, 'El nombre de la prenda es obligatorio.')
        elif cat_id is not None and not categoria_obj:
            messages.error(request, 'La categoría seleccionada no existe.')
        elif precio is None or precio < 0:
            messages.error(request, 'Ingresa un precio válido.')
        elif precio_anterior_invalido:
            messages.error(request, 'Ingresa un precio anterior válido.')
        elif stock is None or stock < 0:
            messages.error(request, 'Ingresa un stock válido.')
        elif nueva_imagen and nueva_imagen.size > MAX_UPLOAD_SIZE_BYTES:
            messages.error(request, 'La foto supera el tamaño máximo permitido (15 MB).')
        else:
            producto.nombre = nombre
            if categoria_obj:
                producto.categoria = categoria_obj
            producto.etiqueta = etiqueta
            producto.stock = stock
            producto.tallas = _combinar_tallas(tallas_sel, tallas_extra)
            producto.descripcion = descripcion
            producto.activo = activo
            producto.precio = precio
            producto.precio_anterior = precio_anterior
            if nueva_imagen:
                producto.imagen = nueva_imagen

            try:
                producto.save()
            except ValueError as exc:
                messages.error(request, str(exc))
            else:
                messages.success(request, f'Cambios guardados en "{producto.nombre}".')
                return redirect('panel_lista')

    tallas_actuales = producto.lista_tallas()
    tallas_custom = [t for t in tallas_actuales if t not in TALLAS_BASE]

    return render(request, 'catalogo/panel_form.html', {
        'producto': producto,
        'categorias': categorias,
        'etiquetas': Producto.ETIQUETAS,
        'tallas_disponibles': TALLAS_BASE,
        'tallas_marcadas': tallas_actuales,
        'tallas_personalizadas': ', '.join(tallas_custom),
    })


@panel_required
@require_POST
def panel_stock_rapido(request, pk, accion):
    with transaction.atomic():
        producto = get_object_or_404(Producto.objects.select_for_update(), pk=pk)
        if accion == 'sumar':
            producto.stock += 1
            producto.save(update_fields=['stock'])
        elif accion == 'restar' and producto.stock > 0:
            producto.stock -= 1
            producto.save(update_fields=['stock'])
        elif accion == 'toggle':
            producto.activo = not producto.activo
            producto.save(update_fields=['activo'])
    return redirect(_safe_referer(request, 'panel_lista'))


@panel_required
@require_POST
def panel_eliminar(request, pk):
    producto = get_object_or_404(Producto, pk=pk)
    nombre = producto.nombre
    producto.delete()
    messages.success(request, f'Se eliminó "{nombre}".')
    return redirect(_safe_referer(request, 'panel_lista'))
