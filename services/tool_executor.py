# -*- coding: utf-8 -*-
"""
Ejecuta las tool_calls devueltas por el LLM usando el ORM del usuario.
NUNCA usa sudo(). Es la última línea de defensa antes del ORM.

Reglas clave:
- Todas las búsquedas usan ilike (nunca =) para tolerancia a mala ortografía.
- Los errores se devuelven como texto al LLM (no se lanzan al usuario).
- Si una búsqueda no encuentra nada, retorna [] vacío para que el LLM
  pueda auto-corregirse (ej. buscar variaciones del nombre).
"""
import base64

import io
import json
import logging
import traceback
from datetime import datetime, date, timedelta

import pytz
import xlsxwriter
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import cm
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer

from odoo.exceptions import AccessError, UserError, ValidationError

from . import security_gate, prompt_sanitizer

_logger = logging.getLogger(__name__)

STAGE_MAPPING = {
    'nuevo': 'stage_nuevo',
    'cotizacion': 'stage_cotizacion',
    'en_juego': 'stage_en_juego',
    'casi_ganado': 'stage_casi_ganado',
    'ganado': 'stage_ganado',
}

DAY_NAME_MAP = {
    'lunes': '0', 'martes': '1', 'miercoles': '2', 'miércoles': '2',
    'jueves': '3', 'viernes': '4', 'sabado': '5', 'sábado': '5', 'domingo': '6',
    'monday': '0', 'tuesday': '1', 'wednesday': '2',
    'thursday': '3', 'friday': '4', 'saturday': '5', 'sunday': '6',
    '0': '0', '1': '1', '2': '2', '3': '3', '4': '4', '5': '5', '6': '6',
}


def execute_single_tool(env, tool_name: str, tool_args: dict) -> str:
    """
    Ejecuta una tool individual y retorna el resultado como string JSON.

    NUNCA lanza excepciones al caller. Todos los errores se convierten
    a texto para que el LLM pueda leerlos y auto-corregirse.

    Args:
        env: Odoo environment del usuario (SIN sudo)
        tool_name: Nombre de la herramienta
        tool_args: Argumentos de la herramienta

    Returns:
        String JSON con el resultado o con el error legible.
    """
    # Verificar permiso via security_gate
    check = security_gate.check_tool_call(env, tool_name, tool_args or {})
    if not check['allowed']:
        return json.dumps({
            'error': f"Permiso denegado: {check['reason']}"
        }, ensure_ascii=False)

    try:
        result = _dispatch(env, tool_name, tool_args or {})
        return json.dumps(result, ensure_ascii=False, default=str)

    except (AccessError, UserError, ValidationError) as e:
        # Errores de negocio → texto legible para que el LLM se auto-corrija
        _logger.info("Tool %s error de negocio: %s", tool_name, e)
        return json.dumps({
            'error': str(e)
        }, ensure_ascii=False)

    except Exception as e:
        _logger.error("Tool %s error inesperado: %s", tool_name, e)
        return json.dumps({
            'error': f"Error interno al ejecutar {tool_name}. Intenta de otra forma."
        }, ensure_ascii=False)


def execute_tool_calls(env, tool_calls: list) -> tuple[list, list]:
    """
    Ejecuta una lista de tool_calls (compatibilidad con código existente).
    """
    executed = []
    blocked = []

    for call in tool_calls:
        tool_name = call.get('name', '')
        tool_args = call.get('args', {}) or {}

        check = security_gate.check_tool_call(env, tool_name, tool_args)
        if not check['allowed']:
            blocked.append({'tool': tool_name, 'reason': check['reason']})
            continue

        try:
            result = _dispatch(env, tool_name, tool_args)
            executed.append({'tool': tool_name, 'result': result})
        except (AccessError, UserError, ValidationError) as e:
            blocked.append({'tool': tool_name, 'reason': str(e)})
        except Exception as e:
            _logger.error("Error ejecutando tool %s: %s", tool_name, e)
            blocked.append({'tool': tool_name, 'reason': 'Error interno al ejecutar la herramienta.'})

    return executed, blocked


def _dispatch(env, tool_name: str, args: dict) -> dict:
    """Despacha la tool al handler correspondiente."""
    handlers = {
        'search_opportunities': _search_opportunities,
        'get_opportunity': _get_opportunity,
        'create_opportunity': _create_opportunity,
        'update_opportunity_stage': _update_opportunity_stage,
        'search_quotations': _search_quotations,
        'get_quotation': _get_quotation,
        'create_quotation': _create_quotation,
        'search_products': _search_products,
        'get_stock_level': _get_stock_level,
        'get_invoices': _get_invoices,
        'search_partners': _search_partners,
        'get_partner': _get_partner,
        'summarize_record': _summarize_record,
        'search_read_records': _search_read_records,
        'create_record': _create_record,
        'write_record': _write_record,
        'delete_record': _delete_record,
        'generar_reporte_pdf': _generar_reporte_pdf,
        'generar_excel_dinamico': _generar_excel_dinamico,
        'generar_pdf_dinamico': _generar_pdf_dinamico,
        'create_scheduled_task': _create_scheduled_task,
        'list_scheduled_tasks': _list_scheduled_tasks,
        'manage_scheduled_task': _manage_scheduled_task,
        # Introspección
        'search_odoo_models': _search_odoo_models,
        'get_model_fields': _get_model_fields,
        'get_available_reports': _get_available_reports,
        # Pilar 2 — Macro-acciones estáticas con búsqueda fuzzy
        'execute_full_sale_flow': _execute_full_sale_flow,
        'create_calendar_event': _create_calendar_event,
        # Pilar 3 — Sandbox dinámico
        'execute_dynamic_odoo_script': _execute_dynamic_odoo_script,
        # Ingesta de documentos
        'get_document_ingestion_guide': _get_document_ingestion_guide,
    }
    handler = handlers.get(tool_name)
    if not handler:
        raise UserError(f"Tool '{tool_name}' no implementada.")
    return handler(env, args)


# ---------------------------------------------------------------------------
# Handlers individuales — todos usan env del usuario (sin sudo)
# Todas las búsquedas usan ilike para tolerancia a ortografía
# ---------------------------------------------------------------------------

def _search_opportunities(env, args: dict) -> dict:
    filters = args.get('filters', {}) or {}
    limit = min(int(args.get('limit', 10)), 20)

    domain = [('company_id', '=', env.company.id)]
    if filters.get('state') == 'open':
        domain.append(('probability', '<', 100))
        domain.append(('active', '=', True))
    if filters.get('user_name'):
        domain.append(('user_id.name', 'ilike', filters['user_name']))

    # Fuzzy por nombre de oportunidad
    name_query = filters.get('name', '')
    # Fuzzy por cliente — primero buscar el partner, luego filtrar por ID
    partner_query = filters.get('partner_name', '')

    if partner_query:
        partner = _fuzzy_find_record(env, 'res.partner', 'name', partner_query)
        if partner:
            domain.append(('partner_id', '=', partner.id))
        else:
            domain.append(('partner_id.name', 'ilike', partner_query))

    if name_query:
        # Búsqueda fuzzy directa sobre crm.lead
        leads = _fuzzy_search_records(
            env, 'crm.lead', 'name', name_query,
            domain_extra=domain, limit=limit,
        )
    else:
        leads = env['crm.lead'].search(domain, limit=limit, order='create_date desc')
    return {
        'count': len(leads),
        'records': [
            {
                'id': l.id,
                'name': prompt_sanitizer.sanitize_context_string(l.name, 200),
                'ref': l.opportunity_ref if hasattr(l, 'opportunity_ref') else '',
                'partner': prompt_sanitizer.sanitize_context_string(l.partner_id.name or '', 100),
                'stage': prompt_sanitizer.sanitize_context_string(l.stage_id.name or '', 100),
                'probability': l.probability,
                'expected_revenue': l.expected_revenue,
            }
            for l in leads
        ],
    }


def _get_opportunity(env, args: dict) -> dict:
    ref = args.get('opportunity_ref', '')
    if not ref:
        return {'error': 'Se requiere la referencia de la oportunidad (ej: OP-00000001).'}

    # Buscar con ilike para tolerancia
    lead = env['crm.lead'].search([
        ('opportunity_ref', 'ilike', ref)
    ], limit=1)

    if not lead:
        return {'found': False, 'message': f"No se encontró la oportunidad '{ref}'. Verifica la referencia."}

    return {
        'found': True,
        'id': lead.id,
        'name': prompt_sanitizer.sanitize_context_string(lead.name, 200),
        'ref': lead.opportunity_ref if hasattr(lead, 'opportunity_ref') else ref,
        'partner': prompt_sanitizer.sanitize_context_string(lead.partner_id.name or '', 100),
        'stage': prompt_sanitizer.sanitize_context_string(lead.stage_id.name or '', 100),
        'probability': lead.probability,
        'expected_revenue': lead.expected_revenue,
        'user': prompt_sanitizer.sanitize_context_string(lead.user_id.name or '', 100),
        'description': prompt_sanitizer.sanitize_context_string(lead.description or '', 500),
    }


def _create_opportunity(env, args: dict) -> dict:
    name = args.get('name', '').strip()
    partner_name = args.get('partner_name', '').strip()
    try:
        expected_revenue = float(args.get('expected_revenue', 0) or 0)
    except (TypeError, ValueError):
        expected_revenue = 0.0

    if not name:
        return {'error': 'El nombre de la oportunidad es requerido.'}

    # Buscar partner con fuzzy (tolerante a errores ortográficos severos)
    partner = None
    if partner_name:
        partner = _fuzzy_find_record(env, 'res.partner', 'name', partner_name)

    vals = {
        'name': name,
        'expected_revenue': expected_revenue,
        'user_id': env.uid,
    }
    if partner:
        vals['partner_id'] = partner.id

    lead = env['crm.lead'].create(vals)
    return {
        'created': True,
        'id': lead.id,
        'ref': lead.opportunity_ref if hasattr(lead, 'opportunity_ref') else '',
        'name': lead.name,
    }


def _update_opportunity_stage(env, args: dict) -> dict:
    ref = args.get('opportunity_ref', '')
    stage_key = args.get('stage', '').lower()

    if stage_key not in STAGE_MAPPING:
        return {'error': f"Etapa inválida '{stage_key}'. Opciones: {', '.join(STAGE_MAPPING.keys())}"}

    lead = env['crm.lead'].search([('opportunity_ref', 'ilike', ref)], limit=1)
    if not lead:
        return {'updated': False, 'message': f"No se encontró la oportunidad '{ref}'."}

    stage_xml_id = STAGE_MAPPING[stage_key]
    stage = env.ref(f'custom_crm.{stage_xml_id}', raise_if_not_found=False)
    if not stage:
        return {'error': f"Etapa '{stage_key}' no encontrada en el sistema."}

    lead.stage_id = stage.id
    return {'updated': True, 'ref': ref, 'new_stage': stage.name}


def _search_quotations(env, args: dict) -> dict:
    filters = args.get('filters', {}) or {}
    limit = min(int(args.get('limit', 10)), 20)

    domain = [('company_id', '=', env.company.id)]
    if filters.get('state'):
        domain.append(('state', '=', filters['state']))

    # Fuzzy por cliente
    partner_query = filters.get('partner_name', '')
    if partner_query:
        partner = _fuzzy_find_record(env, 'res.partner', 'name', partner_query)
        if partner:
            domain.append(('partner_id', '=', partner.id))
        else:
            domain.append(('partner_id.name', 'ilike', partner_query))

    # Fuzzy por nombre/referencia de cotización
    name_query = filters.get('name', '')
    if name_query:
        orders = _fuzzy_search_records(
            env, 'sale.order', 'name', name_query,
            domain_extra=domain, limit=limit,
        )
    else:
        orders = env['sale.order'].search(domain, limit=limit, order='date_order desc')
    return {
        'count': len(orders),
        'records': [
            {
                'id': o.id,
                'name': prompt_sanitizer.sanitize_context_string(o.name, 100),
                'partner': prompt_sanitizer.sanitize_context_string(o.partner_id.name or '', 100),
                'state': o.state,
                'amount_total': o.amount_total,
                'currency': env.company.currency_id.name,
                'date_order': str(o.date_order) if o.date_order else '',
            }
            for o in orders
        ],
    }


def _get_quotation(env, args: dict) -> dict:
    ref = args.get('quotation_ref', '')
    # ilike para tolerancia
    order = env['sale.order'].search([('name', 'ilike', ref)], limit=1)
    if not order:
        return {'found': False, 'message': f"No se encontró la cotización '{ref}'."}

    return {
        'found': True,
        'id': order.id,
        'name': order.name,
        'partner': prompt_sanitizer.sanitize_context_string(order.partner_id.name or '', 100),
        'state': order.state,
        'amount_untaxed': order.amount_untaxed,
        'amount_tax': order.amount_tax,
        'amount_total': order.amount_total,
        'lines_count': len(order.order_line),
    }


def _create_quotation(env, args: dict) -> dict:
    ref = args.get('opportunity_ref', '')
    notes = args.get('notes', '')

    lead = env['crm.lead'].search([('opportunity_ref', 'ilike', ref)], limit=1)
    if not lead:
        return {'error': f"No se encontró la oportunidad '{ref}'. Verifica la referencia."}

    if not lead.partner_id:
        return {'error': f"La oportunidad '{ref}' no tiene un contacto asignado. Asigna un contacto primero."}

    order = env['sale.order'].create({
        'partner_id': lead.partner_id.id,
        'opportunity_id': lead.id,
        'user_id': env.uid,
        'note': prompt_sanitizer.sanitize_context_string(notes, 500) if notes else '',
    })
    return {'created': True, 'id': order.id, 'name': order.name}


def _search_products(env, args: dict) -> dict:
    name = args.get('name', '')
    limit = min(int(args.get('limit', 10)), 20)
    domain_extra = [('sale_ok', '=', True)]
    if name:
        products = _fuzzy_search_records(
            env, 'product.template', 'name', name,
            domain_extra=domain_extra, limit=limit,
        )
    else:
        products = env['product.template'].search(domain_extra, limit=limit)
    return {
        'count': len(products),
        'records': [
            {
                'id': p.id,
                'name': prompt_sanitizer.sanitize_context_string(p.name, 200),
                'type': p.detailed_type,
                'list_price': p.list_price,
                'currency': env.company.currency_id.name,
                'uom': p.uom_id.name if p.uom_id else '',
                'qty_available': p.qty_available,
                'virtual_available': p.virtual_available,
            }
            for p in products
        ],
    }


def _get_stock_level(env, args: dict) -> dict:
    product_id = int(args.get('product_id', 0))
    if not product_id:
        return {'error': 'Se requiere el ID del producto.'}

    product = env['product.product'].browse(product_id)
    if not product.exists():
        return {'found': False, 'message': f'No existe el producto con ID {product_id}.'}

    return {
        'found': True,
        'id': product.id,
        'name': prompt_sanitizer.sanitize_context_string(product.display_name, 200),
        'qty_available': product.qty_available,
        'virtual_available': product.virtual_available,
        'uom': product.uom_id.name if product.uom_id else '',
    }


def _get_invoices(env, args: dict) -> dict:
    partner_name = args.get('partner_name', '')
    date_from = args.get('date_from', '')
    date_to = args.get('date_to', '')

    domain = [
        ('move_type', 'in', ('out_invoice', 'out_refund')),
        ('company_id', '=', env.company.id),
    ]
    if partner_name:
        # Fuzzy: buscar partner primero, luego filtrar facturas por ID
        partner = _fuzzy_find_record(env, 'res.partner', 'name', partner_name)
        if partner:
            domain.append(('partner_id', '=', partner.id))
        else:
            domain.append(('partner_id.name', 'ilike', partner_name))
    if date_from:
        domain.append(('invoice_date', '>=', date_from))
    if date_to:
        domain.append(('invoice_date', '<=', date_to))

    invoices = env['account.move'].search(domain, limit=20, order='invoice_date desc')
    return {
        'count': len(invoices),
        'records': [
            {
                'id': inv.id,
                'name': prompt_sanitizer.sanitize_context_string(inv.name, 100),
                'partner': prompt_sanitizer.sanitize_context_string(inv.partner_id.name or '', 100),
                'state': inv.state,
                'amount_total': inv.amount_total,
                'invoice_date': str(inv.invoice_date) if inv.invoice_date else '',
            }
            for inv in invoices
        ],
    }


def _search_partners(env, args: dict) -> dict:
    """Busca contactos con fuzzy (tolerante a errores ortográficos severos)."""
    name = args.get('name', '')
    limit = min(int(args.get('limit', 10)), 20)
    if name:
        partners = _fuzzy_search_records(
            env, 'res.partner', 'name', name, limit=limit,
        )
    else:
        partners = env['res.partner'].search([], limit=limit)
    return {
        'count': len(partners),
        'records': [
            {
                'id': p.id,
                'name': prompt_sanitizer.sanitize_context_string(p.name or '', 200),
                'email': p.email or '',
                'phone': p.phone or '',
                'mobile': p.mobile or '',
                'is_company': p.is_company,
                'vat': p.vat or '',
                'city': p.city or '',
            }
            for p in partners
        ],
    }


def _get_partner(env, args: dict) -> dict:
    partner_id = int(args.get('partner_id', 0))
    if not partner_id:
        return {'error': 'Se requiere el ID del contacto.'}

    partner = env['res.partner'].browse(partner_id)
    if not partner.exists():
        return {'found': False, 'message': f'No existe el contacto con ID {partner_id}.'}

    return {
        'found': True,
        'id': partner.id,
        'name': prompt_sanitizer.sanitize_context_string(partner.name or '', 200),
        'email': partner.email or '',
        'phone': partner.phone or '',
        'mobile': partner.mobile or '',
        'is_company': partner.is_company,
        'vat': partner.vat or '',
        'street': prompt_sanitizer.sanitize_context_string(partner.street or '', 200),
        'city': partner.city or '',
        'country': partner.country_id.name if partner.country_id else '',
    }


def _summarize_record(env, args: dict) -> dict:
    return {'message': 'Resumen del registro disponible en el contexto de la conversación.'}


# ---------------------------------------------------------------------------
# Tools genéricas CRUD — operan sobre CUALQUIER modelo de Odoo
# El ORM del usuario (sin sudo) se encarga de los permisos reales
# ---------------------------------------------------------------------------

MAX_SEARCH_READ_LIMIT = 200


def _validate_model(env, model_name: str) -> str | None:
    """Valida que el modelo sea accesible. Retorna error string o None."""
    if not model_name:
        return 'Se requiere el nombre del modelo (ej: sale.order, res.partner).'
    if model_name in security_gate.FORBIDDEN_MODELS:
        return f"Acceso al modelo '{model_name}' no permitido por seguridad."
    if model_name not in env:
        return f"El modelo '{model_name}' no existe en Odoo."
    return None


def _clean_search_results(records: list) -> list:
    """Sanitiza los resultados de search_read para serialización JSON."""
    clean = []
    for rec in records:
        clean_rec = {}
        for k, v in rec.items():
            if k in security_gate.FORBIDDEN_FIELDS:
                continue
            if isinstance(v, (list, tuple)) and len(v) == 2 and isinstance(v[0], int):
                clean_rec[k] = {'id': v[0], 'name': str(v[1])}
            elif isinstance(v, bytes):
                continue
            else:
                clean_rec[k] = v
        clean.append(clean_rec)
    return clean


def _search_read_records(env, args: dict) -> dict:
    """
    Consulta universal: lee registros de CUALQUIER modelo de Odoo.
    Usa el ORM del usuario para respetar permisos.

    Args (del LLM):
        model: nombre técnico (ej: 'sale.order', 'account.move', 'hr.employee')
        domain: filtros ORM (ej: [['state','=','sale']])
        fields: campos a leer (ej: ['name','amount_total']). Vacío = todos.
        limit: máximo de registros (default 20, max 200)
        order: orden (ej: 'create_date desc')
    """
    model_name = args.get('model', '')
    error = _validate_model(env, model_name)
    if error:
        return {'error': error}

    domain = args.get('domain', [])
    field_names = args.get('fields', [])
    limit = min(int(args.get('limit', 20)), MAX_SEARCH_READ_LIMIT)
    order = args.get('order', 'id desc')

    if not isinstance(domain, list):
        domain = []
    if field_names:
        field_names = [f for f in field_names if f not in security_gate.FORBIDDEN_FIELDS]

    # Filtrar por empresa activa si el modelo tiene company_id
    # y el domain no lo incluye ya explícitamente
    try:
        model_fields = env[model_name]._fields
        has_company = 'company_id' in model_fields
        domain_has_company = any(
            (isinstance(d, (list, tuple)) and len(d) >= 1 and d[0] == 'company_id')
            for d in domain
        )
        if has_company and not domain_has_company:
            domain = list(domain) + [('company_id', '=', env.company.id)]
    except Exception:
        pass

    try:
        records = env[model_name].search_read(
            domain, fields=field_names or [], limit=limit, order=order,
        )
        return {
            'model': model_name,
            'count': len(records),
            'records': _clean_search_results(records),
        }
    except AccessError as e:
        return {'error': f"No tienes permiso para leer '{model_name}': {e}"}
    except Exception as e:
        return {'error': f"Error consultando '{model_name}': {e}"}


def _create_record(env, args: dict) -> dict:
    """
    Crea un registro en CUALQUIER modelo de Odoo.

    Args (del LLM):
        model: nombre técnico (ej: 'res.partner', 'sale.order')
        values: dict con los valores del nuevo registro
                (ej: {'name': 'Juan', 'email': 'juan@mail.com'})
    """
    model_name = args.get('model', '')
    error = _validate_model(env, model_name)
    if error:
        return {'error': error}

    values = args.get('values', {})
    if not values or not isinstance(values, dict):
        return {'error': 'Se requiere un dict "values" con los campos del nuevo registro.'}

    # Filtrar campos prohibidos
    values = {k: v for k, v in values.items() if k not in security_gate.FORBIDDEN_FIELDS}

    # Regla inviolable (Pilar 5): facturas/asientos SIEMPRE en borrador al crearlos.
    # Ningún documento financiero puede confirmarse automáticamente sin revisión humana.
    if model_name == 'account.move' and values.get('state') == 'posted':
        _logger.warning(
            "_create_record: intento de crear account.move con state='posted' bloqueado "
            "(uid=%s). Forzando state='draft'.", env.uid
        )
        values = {**values, 'state': 'draft'}

    try:
        record = env[model_name].create(values)
        result = {
            'success': True,
            'model': model_name,
            'id': record.id,
        }
        # Intentar obtener nombre del registro
        if hasattr(record, 'name') and record.name:
            result['name'] = str(record.name)
        if hasattr(record, 'display_name'):
            result['display_name'] = str(record.display_name)
        return result

    except (AccessError, UserError, ValidationError) as e:
        return {'error': str(e)}
    except Exception as e:
        return {'error': f"Error creando registro en '{model_name}': {e}"}


def _write_record(env, args: dict) -> dict:
    """
    Actualiza uno o más registros en CUALQUIER modelo de Odoo.

    Args (del LLM):
        model: nombre técnico (ej: 'res.partner')
        record_ids: ID o lista de IDs a actualizar (ej: 42 o [42, 43])
        values: dict con los campos a modificar
                (ej: {'phone': '999888777', 'city': 'Lima'})
    """
    model_name = args.get('model', '')
    error = _validate_model(env, model_name)
    if error:
        return {'error': error}

    record_ids = args.get('record_ids', args.get('record_id'))
    if isinstance(record_ids, int):
        record_ids = [record_ids]
    if not record_ids or not isinstance(record_ids, list):
        return {'error': 'Se requiere record_ids (ID o lista de IDs a actualizar).'}

    values = args.get('values', {})
    if not values or not isinstance(values, dict):
        return {'error': 'Se requiere un dict "values" con los campos a modificar.'}

    values = {k: v for k, v in values.items() if k not in security_gate.FORBIDDEN_FIELDS}

    try:
        records = env[model_name].browse(record_ids)
        if not records.exists():
            return {'error': f"No se encontraron registros con IDs {record_ids} en '{model_name}'."}

        records.write(values)
        return {
            'success': True,
            'model': model_name,
            'updated_ids': record_ids,
            'updated_count': len(records),
        }

    except (AccessError, UserError, ValidationError) as e:
        return {'error': str(e)}
    except Exception as e:
        return {'error': f"Error actualizando '{model_name}': {e}"}


def _delete_record(env, args: dict) -> dict:
    """
    Elimina uno o más registros de CUALQUIER modelo de Odoo.

    Args (del LLM):
        model: nombre técnico (ej: 'res.partner')
        record_ids: ID o lista de IDs a eliminar (ej: 42 o [42, 43])
    """
    model_name = args.get('model', '')
    error = _validate_model(env, model_name)
    if error:
        return {'error': error}

    record_ids = args.get('record_ids', args.get('record_id'))
    if isinstance(record_ids, int):
        record_ids = [record_ids]
    if not record_ids or not isinstance(record_ids, list):
        return {'error': 'Se requiere record_ids (ID o lista de IDs a eliminar).'}

    try:
        records = env[model_name].browse(record_ids)
        if not records.exists():
            return {'error': f"No se encontraron registros con IDs {record_ids} en '{model_name}'."}

        count = len(records)
        names = [r.display_name for r in records]
        records.unlink()
        return {
            'success': True,
            'model': model_name,
            'deleted_ids': record_ids,
            'deleted_count': count,
            'deleted_names': names,
        }

    except (AccessError, UserError, ValidationError) as e:
        return {'error': str(e)}
    except Exception as e:
        return {'error': f"Error eliminando registros de '{model_name}': {e}"}


# ---------------------------------------------------------------------------
# Generación de reportes PDF nativos de Odoo
# ---------------------------------------------------------------------------

def _generar_reporte_pdf(env, args: dict) -> dict:
    """
    Genera un PDF usando los reportes QWeb nativos de Odoo.
    Crea un ir.attachment y retorna su info para adjuntar al chat.

    Args (del LLM):
        report_xml_id: XML ID del reporte (ej: 'sale.report_saleorder')
        record_ids: lista de IDs de registros
        filename: nombre opcional del archivo
    """
    report_xml_id = args.get('report_xml_id', '')
    record_ids = args.get('record_ids', [])
    filename = args.get('filename', '')

    if not report_xml_id:
        return {
            'error': 'Se requiere report_xml_id. Reportes disponibles: '
                     'sale.action_report_saleorder (cotización/venta), '
                     'account.account_invoices (factura), '
                     'sale.action_report_pro_forma_invoice (proforma).'
        }

    if not record_ids or not isinstance(record_ids, list):
        return {'error': 'Se requiere una lista de record_ids (ej: [1, 2, 3]).'}

    try:
        # Buscar el reporte
        report = env.ref(report_xml_id, raise_if_not_found=False)
        if not report:
            return {'error': f"No se encontró el reporte '{report_xml_id}'."}

        # Generar el PDF
        pdf_content, _content_type = env['ir.actions.report']._render_qweb_pdf(
            report, record_ids
        )

        # Nombre del archivo
        if not filename:
            filename = f"{report_xml_id.split('.')[-1]}_{'-'.join(str(i) for i in record_ids)}.pdf"
        if not filename.endswith('.pdf'):
            filename += '.pdf'

        # Crear ir.attachment
        attachment = env['ir.attachment'].create({
            'name': filename,
            'type': 'binary',
            'datas': base64.b64encode(pdf_content).decode('utf-8'),
            'mimetype': 'application/pdf',
            'res_model': 'ai.agent.session',
            'res_id': 0,
        })

        return {
            'success': True,
            'message': f"PDF '{filename}' generado exitosamente.",
            'attachment_id': attachment.id,
            'attachment_name': filename,
        }

    except AccessError as e:
        return {'error': f"No tienes permiso para generar este reporte: {e}"}
    except Exception as e:
        _logger.error("Error generando PDF %s: %s", report_xml_id, e)
        return {'error': f"Error generando el PDF: {e}"}


# ---------------------------------------------------------------------------
# Generación de Excel dinámico
# ---------------------------------------------------------------------------

def _generar_excel_dinamico(env, args: dict) -> dict:
    """
    Genera un archivo Excel a partir de datos estructurados.
    El LLM cruza datos con search_read_records y pasa el resultado aquí.

    Args (del LLM):
        titulo: título del reporte (para la hoja)
        columnas: lista de nombres de columnas (ej: ['Cliente', 'Total', 'Fecha'])
        filas: lista de listas con los datos
               (ej: [['Juan', 1500.0, '2026-01-15'], ['Ana', 2300.0, '2026-01-20']])
        nombre_archivo: nombre del archivo (ej: 'ventas_enero')
    """
    titulo = args.get('titulo', 'Reporte')
    columnas = args.get('columnas', [])
    filas = args.get('filas', [])
    nombre_archivo = args.get('nombre_archivo', 'reporte')

    if not columnas:
        return {'error': 'Se requiere la lista de columnas (ej: ["Cliente", "Total"]).'}

    if not filas:
        return {'error': 'Se requiere la lista de filas con datos.'}

    if not nombre_archivo.endswith('.xlsx'):
        nombre_archivo += '.xlsx'

    try:
        # Crear Excel en memoria
        output = io.BytesIO()
        workbook = xlsxwriter.Workbook(output, {'in_memory': True})
        worksheet = workbook.add_worksheet(titulo[:31])  # Max 31 chars

        # Formatos
        header_fmt = workbook.add_format({
            'bold': True,
            'bg_color': '#714B67',
            'font_color': 'white',
            'border': 1,
            'text_wrap': True,
            'valign': 'vcenter',
        })
        cell_fmt = workbook.add_format({
            'border': 1,
            'text_wrap': True,
            'valign': 'vcenter',
        })
        number_fmt = workbook.add_format({
            'border': 1,
            'num_format': '#,##0.00',
            'valign': 'vcenter',
        })

        # Escribir encabezados
        for col_idx, col_name in enumerate(columnas):
            worksheet.write(0, col_idx, str(col_name), header_fmt)
            worksheet.set_column(col_idx, col_idx, max(len(str(col_name)) + 4, 15))

        # Escribir filas
        for row_idx, fila in enumerate(filas, start=1):
            for col_idx, valor in enumerate(fila):
                if isinstance(valor, (int, float)):
                    worksheet.write_number(row_idx, col_idx, valor, number_fmt)
                else:
                    # write_string() evita que xlsxwriter interprete '=formula' como fórmula
                    worksheet.write_string(row_idx, col_idx, str(valor) if valor else '', cell_fmt)

        workbook.close()
        output.seek(0)
        excel_data = output.getvalue()

        # Crear ir.attachment
        attachment = env['ir.attachment'].create({
            'name': nombre_archivo,
            'type': 'binary',
            'datas': base64.b64encode(excel_data).decode('utf-8'),
            'mimetype': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            'res_model': 'ai.agent.session',
            'res_id': 0,
        })

        return {
            'success': True,
            'message': f"Excel '{nombre_archivo}' generado exitosamente con {len(filas)} filas.",
            'attachment_id': attachment.id,
            'attachment_name': nombre_archivo,
        }

    except Exception as e:
        _logger.error("Error generando Excel: %s", e)
        return {'error': f"Error generando el Excel: {e}"}


# ---------------------------------------------------------------------------
# Generación de PDF dinámico (reportlab) — para listas/reportes personalizados
# ---------------------------------------------------------------------------

def _generar_pdf_dinamico(env, args: dict) -> dict:
    """
    Genera un PDF con tabla de datos usando reportlab.
    Funciona para cualquier lista personalizada (usuarios, productos, etc.)
    que no tiene un reporte QWeb nativo en Odoo.

    Args (del LLM):
        titulo: título del reporte (encabezado del PDF)
        columnas: lista de nombres de columnas (ej: ['Nombre', 'Email', 'Activo'])
        filas: lista de listas con los datos
               (ej: [['Juan', 'juan@x.com', 'Sí'], ['Ana', 'ana@x.com', 'Sí']])
        nombre_archivo: nombre del archivo sin extensión (ej: 'usuarios_sistema')
        orientacion: 'portrait' (vertical, default) o 'landscape' (horizontal)
    """
    titulo = args.get('titulo', 'Reporte')
    columnas = args.get('columnas', [])
    filas = args.get('filas', [])
    nombre_archivo = args.get('nombre_archivo', 'reporte')
    orientacion = (args.get('orientacion') or 'portrait').lower()

    if not columnas:
        return {'error': 'Se requiere la lista de columnas (ej: ["Nombre", "Email"]).'}
    if not filas:
        return {'error': 'Se requiere la lista de filas con datos.'}

    if not nombre_archivo.endswith('.pdf'):
        nombre_archivo += '.pdf'

    try:
        output = io.BytesIO()
        pagesize = landscape(A4) if orientacion == 'landscape' else A4
        doc = SimpleDocTemplate(
            output,
            pagesize=pagesize,
            leftMargin=1.5 * cm,
            rightMargin=1.5 * cm,
            topMargin=2 * cm,
            bottomMargin=2 * cm,
        )

        styles = getSampleStyleSheet()
        story = []

        # Título
        title_style = styles['Title']
        story.append(Paragraph(titulo, title_style))
        story.append(Spacer(1, 0.5 * cm))

        # Subtítulo con fecha y conteo
        from datetime import datetime as _dt
        subtitle = f"Generado el {_dt.now().strftime('%d/%m/%Y %H:%M')} · {len(filas)} registros"
        story.append(Paragraph(subtitle, styles['Normal']))
        story.append(Spacer(1, 0.5 * cm))

        # Tabla: primera fila = encabezados
        table_data = [columnas] + [
            [str(cell) if cell is not None else '' for cell in row]
            for row in filas
        ]

        # Ancho disponible
        page_w = pagesize[0] - 3 * cm  # descontar márgenes
        col_count = len(columnas)
        col_width = page_w / col_count

        table = Table(table_data, colWidths=[col_width] * col_count, repeatRows=1)
        table.setStyle(TableStyle([
            # Encabezado
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#714B67')),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('FONTSIZE', (0, 0), (-1, 0), 9),
            ('ALIGN', (0, 0), (-1, 0), 'CENTER'),
            ('VALIGN', (0, 0), (-1, 0), 'MIDDLE'),
            ('BOTTOMPADDING', (0, 0), (-1, 0), 6),
            ('TOPPADDING', (0, 0), (-1, 0), 6),
            # Filas de datos
            ('FONTNAME', (0, 1), (-1, -1), 'Helvetica'),
            ('FONTSIZE', (0, 1), (-1, -1), 8),
            ('ALIGN', (0, 1), (-1, -1), 'LEFT'),
            ('VALIGN', (0, 1), (-1, -1), 'MIDDLE'),
            ('BOTTOMPADDING', (0, 1), (-1, -1), 4),
            ('TOPPADDING', (0, 1), (-1, -1), 4),
            # Filas alternadas
            ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#F5F0F4')]),
            # Bordes
            ('GRID', (0, 0), (-1, -1), 0.5, colors.HexColor('#CCCCCC')),
            ('LINEBELOW', (0, 0), (-1, 0), 1.5, colors.HexColor('#714B67')),
        ]))
        story.append(table)

        doc.build(story)
        pdf_bytes = output.getvalue()

        attachment = env['ir.attachment'].create({
            'name': nombre_archivo,
            'type': 'binary',
            'datas': base64.b64encode(pdf_bytes).decode('utf-8'),
            'mimetype': 'application/pdf',
            'res_model': 'ai.agent.session',
            'res_id': 0,
        })

        return {
            'success': True,
            'message': f"PDF '{nombre_archivo}' generado exitosamente con {len(filas)} registros.",
            'attachment_id': attachment.id,
            'attachment_name': nombre_archivo,
        }

    except Exception as e:
        _logger.error("Error generando PDF dinámico: %s", e)
        return {'error': f"Error generando el PDF: {e}"}


# ---------------------------------------------------------------------------
# Introspección de Odoo — auto-descubrimiento de modelos, campos y reportes
# ---------------------------------------------------------------------------

# Tipos de campo que son útiles para el LLM (excluye binarios, técnicos, etc.)
_USEFUL_FIELD_TYPES = frozenset([
    'char', 'text', 'html', 'integer', 'float', 'monetary',
    'boolean', 'date', 'datetime', 'selection',
    'many2one', 'many2many', 'one2many',
])

# Prefijos de campos técnicos de Odoo que el LLM no necesita ver
_TECHNICAL_FIELD_PREFIXES = ('message_', 'website_', 'activity_')


def _search_odoo_models(env, args: dict) -> dict:
    """Descubre modelos de Odoo disponibles filtrando por keyword."""
    keyword = (args.get('keyword') or '').strip()
    limit = min(int(args.get('limit', 20)), 50)

    domain = [('transient', '=', False)]
    if keyword:
        domain += ['|', ('model', 'ilike', keyword), ('name', 'ilike', keyword)]

    try:
        models = env['ir.model'].search_read(
            domain,
            ['model', 'name'],
            limit=limit,
            order='model asc',
        )
        return {
            'count': len(models),
            'models': [
                {'model': m['model'], 'label': m['name']}
                for m in models
            ],
        }
    except Exception as e:
        return {'error': f"Error buscando modelos: {e}"}


def _get_model_fields(env, args: dict) -> dict:
    """Devuelve los campos de un modelo de Odoo con su tipo, etiqueta y requerido."""
    model_name = (args.get('model') or '').strip()
    required_only = bool(args.get('required_only', False))

    error = _validate_model(env, model_name)
    if error:
        return {'error': error}

    try:
        ir_model = env['ir.model'].search([('model', '=', model_name)], limit=1)
        if not ir_model:
            return {'error': f"Modelo '{model_name}' no encontrado en ir.model."}

        field_domain = [
            ('model_id', '=', ir_model.id),
            ('ttype', 'in', list(_USEFUL_FIELD_TYPES)),
        ]
        if required_only:
            field_domain.append(('required', '=', True))

        fields = env['ir.model.fields'].search_read(
            field_domain,
            ['name', 'field_description', 'ttype', 'required', 'readonly', 'relation'],
            order='required desc, name asc',
            limit=100,
        )

        # Obtener info de store/compute directamente del ORM (más fiable que ir.model.fields)
        orm_model = env.get(model_name)
        orm_fields = orm_model._fields if orm_model is not None else {}

        result = []
        for f in fields:
            if f['name'] in security_gate.FORBIDDEN_FIELDS:
                continue
            if f['name'].startswith(_TECHNICAL_FIELD_PREFIXES):
                continue
            orm_field = orm_fields.get(f['name'])
            is_stored = getattr(orm_field, 'store', True) if orm_field else True
            entry = {
                'name': f['name'],
                'label': f['field_description'],
                'type': f['ttype'],
                'required': f['required'],
                'store': is_stored,
                'usable_in_domain': is_stored,
            }
            if not is_stored:
                entry['warning'] = 'Campo computado no almacenado — NO usar en domain de search(). Obtener con search_read y filtrar en Python.'
            if f['ttype'] in ('many2one', 'many2many', 'one2many') and f.get('relation'):
                entry['related_model'] = f['relation']
            result.append(entry)

        return {
            'model': model_name,
            'label': ir_model.name,
            'field_count': len(result),
            'fields': result,
        }
    except Exception as e:
        return {'error': f"Error obteniendo campos de '{model_name}': {e}"}


def _get_available_reports(env, args: dict) -> dict:
    """Lista los reportes PDF/HTML disponibles en Odoo con su XML ID."""
    model_filter = (args.get('model') or '').strip()

    domain = [('report_type', 'in', ['qweb-pdf', 'qweb-html'])]
    if model_filter:
        domain.append(('model', 'ilike', model_filter))

    try:
        reports = env['ir.actions.report'].search_read(
            domain,
            ['name', 'model', 'report_type', 'report_name'],
            limit=50,
            order='model asc, name asc',
        )

        # Obtener XML IDs en una sola consulta
        report_ids = [r['id'] for r in reports]
        xml_data = env['ir.model.data'].search_read(
            [('model', '=', 'ir.actions.report'), ('res_id', 'in', report_ids)],
            ['res_id', 'module', 'name'],
        )
        xml_id_map = {d['res_id']: f"{d['module']}.{d['name']}" for d in xml_data}

        return {
            'count': len(reports),
            'reports': [
                {
                    'xml_id': xml_id_map.get(r['id'], ''),
                    'name': r['name'],
                    'model': r['model'],
                    'report_type': r['report_type'],
                }
                for r in reports
            ],
        }
    except Exception as e:
        return {'error': f"Error listando reportes: {e}"}


# ---------------------------------------------------------------------------
# Tareas programadas
# ---------------------------------------------------------------------------


def _create_scheduled_task(env, args: dict) -> dict:
    """
    Crea una tarea programada para el usuario actual.

    Args (del LLM):
        name: descripción de la tarea
        prompt: instrucción a ejecutar cada vez
        frequency: once | daily | weekly | monthly | weekdays
        run_at: para once — "YYYY-MM-DD HH:MM" en hora local del usuario
        run_hour: hora de ejecución (0-23, default 8). No usar con once.
        run_minute: minuto (0-59, default 0). No usar con once.
        day_of_week: lunes, martes, etc. (para weekly)
        day_of_month: 1-31 (para monthly)
        max_runs: máximo de ejecuciones (0=ilimitado)
    """
    name = args.get('name', '').strip()
    prompt = args.get('prompt', '').strip()
    frequency = args.get('frequency', '').strip().lower()

    if not name:
        return {'error': 'Se requiere un nombre para la tarea.'}
    if not prompt:
        return {'error': 'Se requiere la instrucción (prompt) a ejecutar.'}
    if frequency not in ('once', 'daily', 'weekly', 'monthly', 'weekdays'):
        return {
            'error': f"Frecuencia inválida '{frequency}'. "
                     "Opciones: once (una vez), daily (diario), weekly (semanal), "
                     "monthly (mensual), weekdays (lunes a viernes)."
        }

    # Validar límite de tareas por usuario
    max_tasks = int(env['ir.config_parameter'].sudo().get_param(
        'ai_agent.max_scheduled_tasks_per_user', default=10
    ))
    existing_count = env['ai.agent.scheduled_task'].search_count([
        ('user_id', '=', env.uid),
        ('is_active', '=', True),
    ])
    if existing_count >= max_tasks:
        return {'error': f"Has alcanzado el límite de {max_tasks} tareas activas."}

    tz_name = env.user.tz or (env.company.partner_id.tz if env.company.partner_id.tz else 'UTC')
    try:
        tz = pytz.timezone(tz_name)
    except pytz.exceptions.UnknownTimeZoneError:
        tz = pytz.UTC
        tz_name = 'UTC'

    # --- Tarea única (once) ---
    run_at_utc = None
    if frequency == 'once':
        run_at_str = args.get('run_at', '').strip()
        if not run_at_str:
            return {'error': 'Para frequency=once debes proporcionar run_at en formato "YYYY-MM-DD HH:MM".'}
        try:
            run_at_local = datetime.strptime(run_at_str, '%Y-%m-%d %H:%M')
            run_at_local = tz.localize(run_at_local)
            run_at_utc = run_at_local.astimezone(pytz.utc).replace(tzinfo=None)
        except ValueError:
            return {'error': f"Formato de run_at inválido: '{run_at_str}'. Usa 'YYYY-MM-DD HH:MM'."}

        now_utc = datetime.utcnow()
        if run_at_utc <= now_utc:
            return {'error': f"La fecha/hora '{run_at_str}' ya pasó. Indica una fecha futura."}

    # --- Parsear día de la semana (para weekly) ---
    day_of_week = None
    if frequency == 'weekly':
        raw_day = args.get('day_of_week', 'lunes').strip().lower()
        day_of_week = DAY_NAME_MAP.get(raw_day)
        if day_of_week is None:
            return {
                'error': f"Día inválido '{raw_day}'. "
                         "Opciones: lunes, martes, miércoles, jueves, viernes, sábado, domingo."
            }

    hour = int(args.get('run_hour', args.get('hour', 8)))
    minute = int(args.get('run_minute', args.get('minute', 0)))
    hour = max(0, min(23, hour))
    minute = max(0, min(59, minute))

    # Sanitizar el prompt almacenado
    sanitize_result = prompt_sanitizer.check_message(prompt)
    if not sanitize_result['safe']:
        return {'error': 'El prompt de la tarea no es válido por seguridad.'}

    try:
        vals = {
            'name': name[:200],
            'user_id': env.uid,
            'prompt': prompt,
            'frequency': frequency,
            'day_of_week': day_of_week,
            'day_of_month': int(args.get('day_of_month', 1)),
            'run_hour': hour,
            'run_minute': minute,
            'timezone': tz_name,
            'max_runs': int(args.get('max_runs', 1 if frequency == 'once' else 0)),
        }
        if run_at_utc:
            vals['run_at'] = run_at_utc
            vals['next_run'] = run_at_utc

        task = env['ai.agent.scheduled_task'].create(vals)

        # Para tareas recurrentes, compute_next_run calcula la próxima ejecución
        if frequency != 'once':
            task.compute_next_run()

        freq_labels = {
            'once': 'una sola vez',
            'daily': 'diariamente',
            'weekly': 'semanalmente',
            'monthly': 'mensualmente',
            'weekdays': 'de lunes a viernes',
        }

        # Formatear próxima ejecución en hora local
        next_run_str = str(task.next_run)
        if task.next_run:
            next_run_local = pytz.utc.localize(task.next_run).astimezone(tz)
            next_run_str = next_run_local.strftime('%Y-%m-%d %H:%M') + f' ({tz_name})'

        return {
            'success': True,
            'id': task.id,
            'name': task.name,
            'frequency': freq_labels.get(frequency, frequency),
            'next_run': next_run_str,
            'message': (
                f"Tarea '{name}' programada exitosamente. "
                f"Se ejecutará {freq_labels.get(frequency, frequency)}. "
                f"Próxima ejecución: {next_run_str}."
            ),
        }
    except Exception as e:
        return {'error': f"Error creando la tarea: {e}"}


def _list_scheduled_tasks(env, args: dict) -> dict:
    """Lista las tareas programadas del usuario actual."""
    active_only = args.get('active_only', True)
    domain = [('user_id', '=', env.uid)]
    if active_only:
        domain.append(('is_active', '=', True))

    tasks = env['ai.agent.scheduled_task'].search(domain, limit=50)
    return {
        'count': len(tasks),
        'tasks': [
            {
                'id': t.id,
                'name': t.name,
                'frequency': t.frequency,
                'next_run': str(t.next_run) if t.next_run else '',
                'last_run': str(t.last_run) if t.last_run else '',
                'last_run_status': t.last_run_status,
                'run_count': t.run_count,
                'is_active': t.is_active,
            }
            for t in tasks
        ],
    }


def _manage_scheduled_task(env, args: dict) -> dict:
    """
    Gestiona una tarea programada: pausar, reanudar, eliminar o actualizar.

    Args (del LLM):
        task_id: ID de la tarea
        action: pause | resume | delete | update
        values: dict con campos a actualizar (solo para action=update)
    """
    task_id = int(args.get('task_id', 0))
    action = args.get('action', '').lower()

    if not task_id:
        return {'error': 'Se requiere el ID de la tarea (task_id).'}
    if action not in ('pause', 'resume', 'delete', 'update'):
        return {'error': "Acción inválida. Opciones: pause, resume, delete, update."}

    task = env['ai.agent.scheduled_task'].browse(task_id)
    if not task.exists():
        return {'error': f"No se encontró la tarea con ID {task_id}."}

    # Verificar propiedad
    if task.user_id.id != env.uid:
        return {'error': 'No puedes gestionar tareas de otro usuario.'}

    if action == 'pause':
        task.is_active = False
        return {'success': True, 'message': f"Tarea '{task.name}' pausada."}

    elif action == 'resume':
        task.is_active = True
        task.consecutive_failures = 0
        task.compute_next_run()
        return {
            'success': True,
            'message': f"Tarea '{task.name}' reanudada. Próxima ejecución: {task.next_run}.",
        }

    elif action == 'delete':
        name = task.name
        task.unlink()
        return {'success': True, 'message': f"Tarea '{name}' eliminada."}

    elif action == 'update':
        values = args.get('values', {})
        if not values:
            return {'error': 'Se requiere un dict "values" con los campos a modificar.'}
        allowed = {'name', 'prompt', 'frequency', 'day_of_week',
                    'day_of_month', 'run_hour', 'run_minute', 'max_runs'}
        clean_vals = {k: v for k, v in values.items() if k in allowed}
        if not clean_vals:
            return {'error': f"Campos permitidos: {', '.join(allowed)}"}
        task.write(clean_vals)
        task.compute_next_run()
        return {
            'success': True,
            'message': f"Tarea '{task.name}' actualizada. Próxima ejecución: {task.next_run}.",
        }


# ---------------------------------------------------------------------------
# Pilar 2 — Helper: Búsqueda Fuzzy por tokens (tolerante a errores, escala a millones)
# ---------------------------------------------------------------------------

def _build_token_domain(name_field: str, query: str, domain_extra: list) -> list:
    """
    Construye un domain OR con los tokens útiles de la query.

    "val b 300" → tokens ['val', '300'] (descarta tokens < 2 chars)
    → [('name','ilike','val'), '|', ('name','ilike','300')]

    Todo queda en SQL — sin carga de registros en Python.
    """
    tokens = [t for t in query.split() if len(t) >= 2]
    if not tokens:
        return list(domain_extra or [])

    base = list(domain_extra or [])
    # Construir OR entre tokens: ['|', cond1, cond2, '|', cond2, cond3 ...]
    # Odoo domain prefix: N-1 veces '|' antes de N condiciones
    token_conditions = [(name_field, 'ilike', t) for t in tokens]
    or_prefix = ['|'] * (len(token_conditions) - 1)
    return base + or_prefix + token_conditions


def _fuzzy_find_record(env, model: str, name_field: str, query: str,
                        domain_extra=None, **_kwargs):
    """
    Busca UN registro tolerando errores ortográficos.

    Estrategia en tres pasos — todo en SQL, sin carga en memoria Python:
    1. ilike completo  →  "valve 300" encuentra "Valve 300"
    2. AND por tokens  →  "val b 300" → ilike 'val' AND ilike '300' → solo "Valve 300"
    3. OR por tokens   →  fallback amplio si AND no encuentra nada

    El AND antes del OR evita falsos positivos cuando múltiples registros
    comparten un token pero solo uno tiene todos (ej: muchas "CONTROL VALVE"
    vs "Valve 300" que tiene tanto 'val' como '300').
    """
    query_clean = (query or '').strip()
    if not query_clean:
        return env[model].browse()

    base_domain = list(domain_extra or [])

    # Paso 1: ilike completo (maneja errores leves y subcadenas)
    record = env[model].search(
        base_domain + [(name_field, 'ilike', query_clean)], limit=1
    )
    if record:
        return record

    tokens = [t for t in query_clean.lower().split() if len(t) >= 2]
    if not tokens:
        return env[model].browse()

    # Paso 2: AND por tokens — más preciso, requiere todos los tokens
    if len(tokens) > 1:
        and_domain = base_domain + [(name_field, 'ilike', t) for t in tokens]
        record = env[model].search(and_domain, limit=1)
        if record:
            return record

    # Paso 3: OR por tokens — fallback amplio
    token_domain = _build_token_domain(name_field, query_clean.lower(), base_domain)
    if token_domain != base_domain:
        record = env[model].search(token_domain, limit=1)
        if record:
            return record

    # Paso 4: pg_trgm — tolerancia real a errores tipográficos (einstain → Einstein)
    # Requiere base_search_fuzzy (pg_trgm). Obtiene candidatos por similitud,
    # luego re-aplica domain_extra + permisos del usuario vía ORM.
    try:
        table = env[model]._table
        env.cr.execute(
            f"SELECT id FROM {table} WHERE {name_field} %% %s "
            f"ORDER BY similarity({name_field}, %s) DESC LIMIT 20",
            [query_clean, query_clean]
        )
        rows = env.cr.fetchall()
        if rows:
            candidate_ids = [r[0] for r in rows]
            record = env[model].search(
                base_domain + [('id', 'in', candidate_ids)], limit=1
            )
            if record:
                return record
    except Exception:
        pass  # pg_trgm no disponible

    return env[model].browse()


def _fuzzy_search_records(env, model: str, name_field: str, query: str,
                           domain_extra=None, limit=20, **_kwargs):
    """
    Busca MÚLTIPLES registros tolerando errores ortográficos.

    Estrategia en tres pasos — igual que _fuzzy_find_record pero retorna
    hasta `limit` resultados.
    """
    query_clean = (query or '').strip()
    if not query_clean:
        return env[model].browse()

    base_domain = list(domain_extra or [])

    # Paso 1: ilike completo
    records = env[model].search(
        base_domain + [(name_field, 'ilike', query_clean)], limit=limit
    )
    if records:
        return records

    tokens = [t for t in query_clean.lower().split() if len(t) >= 2]
    if not tokens:
        return env[model].browse()

    # Paso 2: AND por tokens — más preciso
    if len(tokens) > 1:
        and_domain = base_domain + [(name_field, 'ilike', t) for t in tokens]
        records = env[model].search(and_domain, limit=limit)
        if records:
            return records

    # Paso 3: OR por tokens — fallback amplio
    token_domain = _build_token_domain(name_field, query_clean.lower(), base_domain)
    if token_domain != base_domain:
        records = env[model].search(token_domain, limit=limit)
        if records:
            return records

    # Paso 4: pg_trgm — tolerancia real a errores tipográficos
    try:
        table = env[model]._table
        env.cr.execute(
            f"SELECT id FROM {table} WHERE {name_field} %% %s "
            f"ORDER BY similarity({name_field}, %s) DESC LIMIT %s",
            [query_clean, query_clean, limit * 3]
        )
        rows = env.cr.fetchall()
        if rows:
            candidate_ids = [r[0] for r in rows]
            records = env[model].search(
                base_domain + [('id', 'in', candidate_ids)], limit=limit
            )
            if records:
                return records
    except Exception:
        pass  # pg_trgm no disponible

    return env[model].browse()


# ---------------------------------------------------------------------------
# Pilar 2 — Macro-acción: Flujo completo de venta en una transacción
# ---------------------------------------------------------------------------

def _execute_full_sale_flow(env, args: dict) -> dict:
    """
    Macro-acción: crea lead CRM + cotización + líneas en UNA transacción.
    Usa búsqueda fuzzy para cliente y productos (tolerante a ortografía).

    Args (del LLM):
        partner_name: nombre del cliente (fuzzy)
        products: lista de {product_name, qty, price_unit}
    """
    partner_name = (args.get('partner_name') or '').strip()
    products = args.get('products', [])

    if not partner_name:
        return {'error': 'Se requiere el nombre del cliente (partner_name).'}
    if not products:
        return {'error': 'Se requiere al menos un producto en la lista "products".'}

    try:
        with env.cr.savepoint():
            # 1. Buscar cliente con fuzzy
            partner = _fuzzy_find_record(env, 'res.partner', 'name', partner_name)
            if not partner:
                return {
                    'error': (
                        f"No se encontró el cliente '{partner_name}'. "
                        f"Usa search_partners para buscar el nombre exacto."
                    )
                }

            # 2. Crear lead (oportunidad CRM)
            lead = env['crm.lead'].create({
                'name': f"Oportunidad {partner.name}",
                'partner_id': partner.id,
                'user_id': env.uid,
            })

            # 3. Crear cotización vinculada al lead
            order = env['sale.order'].create({
                'partner_id': partner.id,
                'opportunity_id': lead.id,
                'user_id': env.uid,
            })

            # 4. Crear líneas de producto
            lines_created = []
            for prod_data in products:
                prod_name = (prod_data.get('product_name') or '').strip()
                try:
                    qty = float(prod_data.get('qty', 1) or 1)
                except (TypeError, ValueError):
                    qty = 1.0
                try:
                    price_unit = float(prod_data.get('price_unit', 0) or 0)
                except (TypeError, ValueError):
                    price_unit = 0.0

                if not prod_name:
                    continue

                # Buscar product.product con fuzzy (variante)
                product = _fuzzy_find_record(
                    env, 'product.product', 'name', prod_name,
                    domain_extra=[('sale_ok', '=', True)],
                )
                # Si no encuentra variante, intentar product.template
                if not product:
                    tmpl = _fuzzy_find_record(
                        env, 'product.template', 'name', prod_name,
                        domain_extra=[('sale_ok', '=', True)],
                    )
                    if tmpl:
                        product = tmpl.product_variant_ids[:1]

                if not product:
                    lines_created.append({
                        'warning': f"Producto '{prod_name}' no encontrado — línea omitida.",
                    })
                    continue

                line = env['sale.order.line'].create({
                    'order_id': order.id,
                    'product_id': product.id,
                    'product_uom_qty': qty,
                    'price_unit': price_unit if price_unit > 0 else product.lst_price,
                })
                lines_created.append({
                    'product': prompt_sanitizer.sanitize_context_string(product.name, 100),
                    'qty': qty,
                    'price_unit': line.price_unit,
                    'subtotal': line.price_subtotal,
                })

            lead_ref = lead.opportunity_ref if hasattr(lead, 'opportunity_ref') else ''

            return {
                'success': True,
                'lead_id': lead.id,
                'lead_ref': lead_ref,
                'order_id': order.id,
                'order_name': order.name,
                'partner': partner.name,
                'lines': lines_created,
                'amount_total': order.amount_total,
                'message': (
                    f"Flujo completo creado exitosamente: "
                    f"Oportunidad {lead_ref} + Cotización {order.name} "
                    f"para {partner.name} con {len([l for l in lines_created if 'product' in l])} "
                    f"línea(s) de producto."
                ),
            }

    except (AccessError, UserError, ValidationError) as e:
        return {'error': str(e)}
    except Exception as e:
        _logger.error("execute_full_sale_flow error: %s", e)
        return {'error': f"Error en el flujo de venta: {e}"}


# ---------------------------------------------------------------------------
# Pilar 2 — Macro-acción: Crear evento de calendario con conversión TZ
# ---------------------------------------------------------------------------

def _create_calendar_event(env, args: dict) -> dict:
    """
    Crea un evento de calendario con conversión automática TZ local → UTC naive.

    La conversión usa pytz con la zona horaria del usuario (env.user.tz).
    Odoo almacena fechas como UTC naive (sin tzinfo) — esto es CRÍTICO.

    Args (del LLM):
        name: título del evento
        start_local: fecha/hora inicio en hora local "YYYY-MM-DD HH:MM"
        stop_local: fecha/hora fin en hora local "YYYY-MM-DD HH:MM" (opcional)
        partner_names: lista de nombres de participantes (fuzzy)
    """
    name = (args.get('name') or '').strip()
    start_local = (args.get('start_local') or '').strip()
    stop_local = (args.get('stop_local') or '').strip()
    partner_names = args.get('partner_names', []) or []

    if not name:
        return {'error': 'Se requiere el nombre/título del evento.'}
    if not start_local:
        return {'error': 'Se requiere start_local con formato "YYYY-MM-DD HH:MM".'}

    # Obtener zona horaria del usuario
    tz_name = env.user.tz or 'UTC'
    try:
        tz = pytz.timezone(tz_name)
    except pytz.exceptions.UnknownTimeZoneError:
        tz = pytz.UTC
        tz_name = 'UTC'

    # Parsear fechas
    fmt = '%Y-%m-%d %H:%M'
    try:
        dt_start_local = datetime.strptime(start_local, fmt)
    except ValueError:
        return {'error': f"Formato de fecha incorrecto para start_local: '{start_local}'. Usar YYYY-MM-DD HH:MM"}

    if stop_local:
        try:
            dt_stop_local = datetime.strptime(stop_local, fmt)
        except ValueError:
            return {'error': f"Formato de fecha incorrecto para stop_local: '{stop_local}'. Usar YYYY-MM-DD HH:MM"}
    else:
        dt_stop_local = dt_start_local + timedelta(hours=1)

    # Convertir a UTC naive — .replace(tzinfo=None) es OBLIGATORIO para Odoo
    dt_start_utc = tz.localize(dt_start_local).astimezone(pytz.utc).replace(tzinfo=None)
    dt_stop_utc = tz.localize(dt_stop_local).astimezone(pytz.utc).replace(tzinfo=None)

    if dt_stop_utc <= dt_start_utc:
        dt_stop_utc = dt_start_utc + timedelta(hours=1)

    # Buscar participantes con fuzzy (incluir siempre al usuario actual)
    partner_ids = [(4, env.user.partner_id.id)]
    attendees_log = [env.user.name]

    for pname in partner_names:
        pname = (pname or '').strip()
        if not pname:
            continue
        partner = _fuzzy_find_record(env, 'res.partner', 'name', pname)
        if partner:
            partner_ids.append((4, partner.id))
            attendees_log.append(partner.name)
        else:
            attendees_log.append(f"[no encontrado: {pname}]")

    try:
        event = env['calendar.event'].create({
            'name': name,
            'start': dt_start_utc,
            'stop': dt_stop_utc,
            'partner_ids': partner_ids,
            'user_id': env.uid,
        })

        return {
            'success': True,
            'event_id': event.id,
            'name': name,
            'start_local': start_local,
            'tz_user': tz_name,
            'start_utc': str(dt_start_utc),
            'stop_utc': str(dt_stop_utc),
            'attendees': attendees_log,
            'message': (
                f"Evento '{name}' creado para el {start_local} ({tz_name}). "
                f"Participantes: {', '.join(attendees_log)}."
            ),
        }

    except (AccessError, UserError, ValidationError) as e:
        return {'error': str(e)}
    except Exception as e:
        _logger.error("create_calendar_event error: %s", e)
        return {'error': f"Error creando el evento: {e}"}


# ---------------------------------------------------------------------------
# Pilar 3 — Sandbox dinámico: ejecuta código Python/ORM al vuelo
# ---------------------------------------------------------------------------

def _execute_dynamic_odoo_script(env, args: dict) -> dict:
    """
    Sandbox dinámico: el LLM escribe código Python/ORM y lo ejecutamos.

    SEGURIDAD:
    - safe_eval de Odoo (sin imports arbitrarios, sin builtins peligrosos)
    - with env.cr.savepoint(): rollback automático si el script falla

    HARD LIMIT (Pilar 4):
    - SET LOCAL statement_timeout = '20s' antes de ejecutar

    SELF-CORRECTION (Pilar 3):
    - Si el script falla, devuelve el traceback AL LLM (no al usuario)
    - El LLM lee el error y reintenta con código corregido (máx 3 iter del loop)

    Args (del LLM):
        script: código Python. DEBE definir result = ... al final.
    """
    from odoo.tools.safe_eval import safe_eval

    script = (args.get('script') or '').strip()
    if not script:
        return {
            'error': 'Se requiere el parámetro "script" con el código Python a ejecutar.',
        }

    # Hard Limit 1 — DB Timeout 20 segundos (Pilar 4)
    try:
        env.cr.execute("SET LOCAL statement_timeout = '20s'")
    except Exception:
        pass  # No bloquear si el SET falla (ej: contexto de test)

    # Proxy de seguridad del env para el sandbox:
    # - Bloquea acceso a FORBIDDEN_MODELS vía env['modelo']
    # - Bloquea env.sudo() para evitar escalada de privilegios
    class _SandboxEnv:
        def __init__(self, real_env):
            object.__setattr__(self, '_e', real_env)

        def __getitem__(self, model_name):
            if model_name in security_gate.FORBIDDEN_MODELS:
                raise AccessError(
                    f"El modelo '{model_name}' no está disponible en el sandbox."
                )
            return object.__getattribute__(self, '_e')[model_name]

        def __getattr__(self, name):
            if name == 'sudo':
                raise AccessError(
                    "sudo() no está permitido en el sandbox del agente IA."
                )
            return getattr(object.__getattribute__(self, '_e'), name)

    # Helpers fuzzy para el sandbox — el LLM puede llamarlos directamente
    sandbox_env = _SandboxEnv(env)

    def _sandbox_fuzzy_find(model, query, name_field='name', domain_extra=None):
        """
        Busca UN registro tolerando errores ortográficos (ilike + OR por tokens).
        Escala a millones de registros — todo en SQL.
        Ej: fuzzy_find('res.partner', 'pepsi col') → Pepsi-Cola
            fuzzy_find('product.template', 'val b 300') → Valve 300
        """
        return _fuzzy_find_record(env, model, name_field, query, domain_extra=domain_extra)

    def _sandbox_fuzzy_search(model, query, name_field='name', domain_extra=None, limit=20):
        """
        Busca MÚLTIPLES registros tolerando errores ortográficos (ilike + OR por tokens).
        Escala a millones de registros — todo en SQL.
        Ej: fuzzy_search('product.template', 'valv', limit=10) → [Valve 100, Valve 300, ...]
        """
        return _fuzzy_search_records(env, model, name_field, query,
                                     domain_extra=domain_extra, limit=limit)

    # Calcular fecha/hora local de la empresa para evitar errores de zona horaria
    # El servidor corre en UTC — el LLM debe usar today_local/now_local en vez de datetime.now()
    try:
        _tz = pytz.timezone(env.user.tz or env.company.partner_id.tz or 'UTC')
        _now_local = datetime.now(_tz)
        _today_local = _now_local.date()
    except Exception:
        _now_local = datetime.utcnow()
        _today_local = _now_local.date()

    # Contexto seguro para safe_eval (solo lo que el LLM necesita)
    eval_ctx = {
        'env': sandbox_env,
        'datetime': datetime,
        'date': date,
        'timedelta': timedelta,
        'fuzzy_find': _sandbox_fuzzy_find,
        'fuzzy_search': _sandbox_fuzzy_search,
        # Variables de fecha/hora local pre-calculadas — USAR SIEMPRE en vez de datetime.now()
        'today_local': _today_local,        # date: fecha local de hoy
        'now_local': _now_local,            # datetime: fecha+hora local ahora
        'today_str': str(_today_local),     # str 'YYYY-MM-DD' para domains
        'result': None,
    }

    try:
        with env.cr.savepoint():
            safe_eval(script, eval_ctx, mode='exec', nocopy=True)
            result = eval_ctx.get('result', 'Script ejecutado (sin variable result definida).')

        # Detectar truncación: si el resultado es una lista que alcanzó el límite
        # el LLM debe advertir al usuario que pueden existir más registros
        truncation_warning = None
        if isinstance(result, list) and len(result) >= 200:
            truncation_warning = (
                f'ADVERTENCIA_TRUNCACION: resultado truncado a {len(result)} registros '
                f'(límite máximo alcanzado). HAY MÁS DATOS NO INCLUIDOS. '
                f'Si calculaste un total sumando esta lista, el resultado ES INCORRECTO. '
                f'Debes re-ejecutar inmediatamente usando read_group() para obtener el total exacto.'
            )
        elif isinstance(result, list) and len(result) >= 50:
            truncation_warning = (
                f'NOTA: Se retornaron {len(result)} registros con limit. '
                f'Si necesitas un total exacto, usa read_group() en lugar de sumar esta lista.'
            )

        response = {'success': True, 'result': result}
        if truncation_warning:
            response['truncation_warning'] = truncation_warning
        return response

    except Exception as e:
        tb = traceback.format_exc()
        _logger.info("Dynamic script falló (uid=%s), enviando traceback al LLM", env.uid)

        # Capturar timeout de PostgreSQL específicamente (pgcode 57014)
        pg_code = getattr(e, 'pgcode', None)
        if pg_code == '57014':
            return {
                'ERROR_SCRIPT': True,
                'error_type': 'DB_TIMEOUT',
                'traceback': tb,
                'hint': (
                    'La query superó el límite de 20 segundos. '
                    'Optimiza usando read_group() en lugar de iterar registros. '
                    'Agrega limit=200 en búsquedas. Corrige el script y reintenta.'
                ),
            }

        # Error genérico — devolver traceback completo al LLM para self-correction
        return {
            'ERROR_SCRIPT': True,
            'error_type': 'EXECUTION_ERROR',
            'traceback': tb,
            'hint': 'Analiza el traceback, corrige el script y vuelve a intentarlo.',
        }


# ---------------------------------------------------------------------------
# Ingesta de documentos — guía por tipo de documento
# ---------------------------------------------------------------------------

def _get_document_ingestion_guide(env, args: dict) -> dict:
    """
    Devuelve la guía completa para ingresar un tipo de documento en Odoo.
    Incluye: modelo destino, campos requeridos, formato de líneas y notas.

    Úsala como PRIMER PASO al analizar un documento adjunto (imagen o PDF)
    antes de crear cualquier registro en el sistema.
    """
    tipo = (args.get('tipo_documento') or '').strip().lower()

    guides = {
        'factura_proveedor': {
            'tipo_doc': 'Factura / boleta de proveedor (compra)',
            'modelo_odoo': 'account.move',
            'campos_requeridos': {
                'move_type': '"in_invoice" — FIJO, no cambiar',
                'partner_id': 'ID del proveedor (buscar con search_partners)',
                'invoice_date': 'Fecha de la factura formato YYYY-MM-DD',
                'ref': 'Número de factura del proveedor (ej: F001-00001234)',
                'invoice_line_ids': 'Líneas usando ORM format: [(0, 0, {campos_linea})]',
            },
            'campos_linea': {
                'name': 'Descripción del producto o servicio',
                'quantity': 'Cantidad (número)',
                'price_unit': 'Precio unitario (número)',
                'product_id': 'ID del producto — OPCIONAL (buscar con search_products)',
            },
            'ejemplo_create_record': {
                'model': 'account.move',
                'values': {
                    'move_type': 'in_invoice',
                    'partner_id': '<ID_PROVEEDOR>',
                    'invoice_date': '2026-03-24',
                    'ref': 'F001-00001234',
                    'invoice_line_ids': [
                        [0, 0, {'name': 'Válvula industrial 2"', 'quantity': 5, 'price_unit': 350.00}],
                        [0, 0, {'name': 'Codo de 90° acero', 'quantity': 10, 'price_unit': 45.00}],
                    ],
                },
            },
            'notas': [
                'NUNCA llamar action_post() — dejar en borrador para revisión humana',
                'Si el proveedor no existe, crear primero con create_record en res.partner',
                'El campo invoice_line_ids acepta el formato de lista de Python: [[0, 0, {...}], ...]',
                'Para ver cuentas contables disponibles usa get_model_fields en account.account',
            ],
        },
        'factura_venta': {
            'tipo_doc': 'Factura emitida a cliente (venta)',
            'modelo_odoo': 'account.move',
            'campos_requeridos': {
                'move_type': '"out_invoice" — FIJO, no cambiar',
                'partner_id': 'ID del cliente (buscar con search_partners)',
                'invoice_date': 'Fecha de emisión formato YYYY-MM-DD',
                'invoice_line_ids': 'Líneas: [(0, 0, {name, quantity, price_unit})]',
            },
            'campos_linea': {
                'name': 'Descripción',
                'quantity': 'Cantidad',
                'price_unit': 'Precio unitario',
                'product_id': 'ID del producto — OPCIONAL',
            },
            'notas': [
                'NUNCA llamar action_post() — dejar en borrador',
                'Este módulo tiene validación extra (external_invoice_data) — no confirmar desde el agente',
            ],
        },
        'orden_compra': {
            'tipo_doc': 'Orden de compra a proveedor (purchase order)',
            'modelo_odoo': 'purchase.order',
            'advertencia': 'Verificar con search_odoo_models que purchase.order esté instalado',
            'campos_requeridos': {
                'partner_id': 'ID del proveedor',
                'date_order': 'Fecha de la orden formato "YYYY-MM-DD HH:MM:SS"',
                'order_line': 'Líneas: [(0, 0, {campos_linea})]',
            },
            'campos_linea': {
                'product_id': 'ID del producto (buscar con search_products)',
                'name': 'Descripción del producto',
                'product_qty': 'Cantidad',
                'price_unit': 'Precio unitario',
                'date_planned': 'Fecha de entrega prevista "YYYY-MM-DD HH:MM:SS"',
            },
            'notas': [
                'NUNCA llamar button_confirm() — dejar en borrador',
                'date_planned en cada línea es obligatorio en muchas versiones de Odoo',
            ],
        },
        'cotizacion_venta': {
            'tipo_doc': 'Cotización / presupuesto para cliente',
            'modelo_odoo': 'sale.order',
            'preferir': (
                'Usar execute_full_sale_flow cuando sea posible — crea oportunidad CRM '
                '+ cotización + líneas en una sola transacción atómica con búsqueda fuzzy.'
            ),
            'campos_requeridos': {
                'partner_id': 'ID del cliente',
                'order_line': 'Líneas: [(0, 0, {campos_linea})]',
            },
            'campos_linea': {
                'product_id': 'ID del producto',
                'product_uom_qty': 'Cantidad',
                'price_unit': 'Precio unitario (0 = usar precio de lista)',
            },
            'notas': [
                'NUNCA llamar action_confirm() — dejar como cotización (draft)',
                'Si el cliente no existe, crear en res.partner primero',
            ],
        },
        'contacto': {
            'tipo_doc': 'Contacto, empresa o tarjeta de presentación',
            'modelo_odoo': 'res.partner',
            'campos_requeridos': {
                'name': 'Nombre completo o razón social',
                'is_company': 'True si es empresa/RUC, False si es persona natural',
            },
            'campos_opcionales': {
                'email': 'Correo electrónico',
                'phone': 'Teléfono fijo',
                'mobile': 'Celular',
                'vat': 'RUC / DNI / NIT / CUIT',
                'street': 'Dirección',
                'city': 'Ciudad',
                'website': 'Sitio web',
            },
            'notas': [
                'Verificar antes con search_partners para evitar duplicados',
                'Para Perú: vat debe tener el formato de RUC (11 dígitos) o DNI (8 dígitos)',
            ],
        },
        'producto': {
            'tipo_doc': 'Producto o servicio de un catálogo',
            'modelo_odoo': 'product.template',
            'campos_requeridos': {
                'name': 'Nombre del producto',
                'type': '"consu" (consumible), "service" (servicio), "product" (almacenable/storable)',
                'list_price': 'Precio de venta al público',
            },
            'campos_opcionales': {
                'default_code': 'Referencia interna / código de producto',
                'standard_price': 'Costo del producto',
                'description': 'Descripción completa',
                'description_sale': 'Descripción en cotizaciones',
            },
            'notas': [
                'Para catálogos con múltiples productos, crear cada uno por separado con create_record',
                'Verificar con search_products si el producto ya existe antes de duplicar',
                'El precio list_price es el precio de venta; standard_price es el costo',
            ],
        },
    }

    if tipo not in guides:
        return {
            'tipos_disponibles': list(guides.keys()),
            'uso': (
                'Llama esta tool con uno de los tipos disponibles según el documento analizado. '
                'Ejemplo: get_document_ingestion_guide(tipo_documento="factura_proveedor")'
            ),
            'error': f"Tipo '{tipo}' no reconocido.",
        }

    return {
        'guia': guides[tipo],
        'recordatorio': (
            'REGLA INVIOLABLE: Crear SIEMPRE en borrador. '
            'NUNCA llamar action_post / action_confirm / button_confirm. '
            'El usuario debe revisar y confirmar manualmente.'
        ),
    }
