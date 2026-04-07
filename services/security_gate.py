# -*- coding: utf-8 -*-
"""
Capa de autorización mínima: protege solo lo verdaderamente peligroso.
El ORM de Odoo se encarga de los permisos del usuario (sin sudo).
"""
import logging

_logger = logging.getLogger(__name__)

# Modelos que NUNCA pueden ser accedidos via el agente (seguridad del sistema)
FORBIDDEN_MODELS = frozenset([
    'ir.config_parameter',  # puede contener API keys
    'ir.rule',              # reglas de acceso
    'ir.model.access',      # permisos
    'base.automation',      # automatizaciones con código Python
    'ir.actions.server',    # acciones de servidor con código ejecutable
    'mail.gateway',         # credenciales de correo entrante
    'fetchmail.server',     # credenciales de correo
    'ir.mail_server',       # configuración SMTP saliente con credenciales
])

# Campos que NUNCA se incluyen en respuestas del agente
FORBIDDEN_FIELDS = frozenset([
    'password',
    'password_crypt',
    'new_password',
    'api_key',
    'token',
    'access_token',
    'refresh_token',
    'private_key',
    'secret',
    'credential',
    'db_password',
    'smtp_password',
    'smtp_user',
    'smtp_encryption',
    'smtp_host',
    'smtp_port',
])

# Todas las tools disponibles — sin restricción por grupo.
# El ORM de Odoo se encarga de los permisos reales del usuario.
ALL_TOOLS = frozenset([
    # Tools específicas (CRM/Ventas)
    'summarize_record',
    'search_partners',
    'get_partner',
    'search_opportunities',
    'get_opportunity',
    'create_opportunity',
    'update_opportunity_stage',
    'search_quotations',
    'get_quotation',
    'create_quotation',
    'search_products',
    'get_stock_level',
    'get_invoices',
    # Tools genéricas (CRUD universal)
    'search_read_records',
    'create_record',
    'write_record',
    'delete_record',
    # Generación de archivos
    'generar_reporte_pdf',
    'generar_excel_dinamico',
    'generar_pdf_dinamico',
    # Tareas programadas
    'create_scheduled_task',
    'list_scheduled_tasks',
    'manage_scheduled_task',
    # Introspección de Odoo
    'search_odoo_models',
    'get_model_fields',
    'get_available_reports',
    # Pilar 2 — Macro-acciones estáticas con búsqueda fuzzy
    'execute_full_sale_flow',
    'create_calendar_event',
    # Pilar 3 — Sandbox dinámico
    'execute_dynamic_odoo_script',
    # Ingesta de documentos
    'get_document_ingestion_guide',
])


def get_allowed_tools(env) -> frozenset:
    """Retorna todas las tools — el ORM filtra por permisos del usuario."""
    return ALL_TOOLS


def check_tool_call(env, tool_name: str, tool_args: dict) -> dict:
    """
    Verifica si la tool puede ejecutarse.
    Solo bloquea modelos verdaderamente peligrosos.
    """
    if tool_name not in ALL_TOOLS:
        return {
            'allowed': False,
            'reason': f"La tool '{tool_name}' no está registrada en el sistema.",
        }

    # Verificar modelos prohibidos en los args
    model = tool_args.get('model', '')
    if model and model in FORBIDDEN_MODELS:
        return {
            'allowed': False,
            'reason': f"Acceso al modelo '{model}' no permitido por seguridad del sistema.",
        }

    return {'allowed': True, 'reason': None}


def filter_record_fields(record_dict: dict) -> dict:
    """Elimina campos sensibles de un dict de registro."""
    return {
        k: v for k, v in record_dict.items()
        if k not in FORBIDDEN_FIELDS
    }
