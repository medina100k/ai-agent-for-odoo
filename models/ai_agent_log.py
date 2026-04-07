# -*- coding: utf-8 -*-
import hashlib
import json

from odoo import models, fields, api
from odoo.exceptions import AccessError


class AiAgentLog(models.Model):
    _name = 'ai.agent.log'
    _description = 'Registro de auditoría del agente IA'
    _order = 'timestamp desc'

    # Solo lectura para todos (ningún grupo tiene perm_write en ir.model.access.csv)
    timestamp = fields.Datetime(
        string='Fecha/Hora',
        default=fields.Datetime.now,
        readonly=True,
        index=True,
    )
    user_id = fields.Many2one(
        'res.users',
        string='Usuario',
        required=True,
        readonly=True,
        ondelete='restrict',
        index=True,
    )
    session_token = fields.Char(
        string='Token de sesión',
        readonly=True,
        help='Token de sesión del agente (no la sesión de Odoo)',
    )
    input_hash = fields.Char(
        string='Hash del mensaje',
        readonly=True,
        help='SHA-256 del mensaje del usuario. No se guarda el texto plano.',
    )
    input_length = fields.Integer(
        string='Longitud del mensaje',
        readonly=True,
    )
    prompt_injection_detected = fields.Boolean(
        string='Injection detectada',
        default=False,
        readonly=True,
    )
    injection_pattern = fields.Char(
        string='Patrón detectado',
        readonly=True,
        help='Patrón de injection que fue detectado, si aplica.',
    )
    tool_calls_requested = fields.Text(
        string='Tools solicitadas por el agente',
        readonly=True,
        help='JSON: lista de tool_calls que el agente solicitó ejecutar',
    )
    tool_calls_executed = fields.Text(
        string='Tools ejecutadas',
        readonly=True,
        help='JSON: lista de tool_calls que realmente se ejecutaron',
    )
    tool_calls_blocked = fields.Text(
        string='Tools bloqueadas',
        readonly=True,
        help='JSON: tool_calls bloqueadas y su razón',
    )
    models_accessed = fields.Char(
        string='Modelos accedidos',
        readonly=True,
        help='Lista de modelos Odoo consultados en esta interacción',
    )
    response_time_ms = fields.Integer(
        string='Tiempo de respuesta (ms)',
        readonly=True,
    )
    openclaw_session_id = fields.Char(
        string='Session ID del agente',
        readonly=True,
    )
    ip_address = fields.Char(
        string='IP del cliente',
        readonly=True,
    )
    status = fields.Selection([
        ('ok', 'OK'),
        ('blocked_injection', 'Bloqueado - Injection'),
        ('blocked_permission', 'Bloqueado - Permiso'),
        ('error_openclaw', 'Error - LLM'),
        ('error_odoo', 'Error - Odoo'),
    ], string='Estado', default='ok', readonly=True, index=True)
    error_message = fields.Text(
        string='Detalle del error',
        readonly=True,
    )
    # --- Tokens (para auditoría de costos) ---
    prompt_tokens = fields.Integer(
        string='Tokens de entrada',
        readonly=True,
        default=0,
        help='Tokens consumidos en los prompts enviados al LLM (acumulado de todas las iteraciones)',
    )
    completion_tokens = fields.Integer(
        string='Tokens de salida',
        readonly=True,
        default=0,
        help='Tokens generados por el LLM en las respuestas (acumulado de todas las iteraciones)',
    )
    total_tokens = fields.Integer(
        string='Tokens totales',
        readonly=True,
        default=0,
        help='Total de tokens consumidos en esta interacción (prompt + completion)',
    )
    loop_iterations = fields.Integer(
        string='Iteraciones del agente',
        readonly=True,
        default=0,
        help='Número de iteraciones del Agentic Loop para responder esta consulta',
    )
    # --- Calificación del usuario ---
    feedback = fields.Selection([
        ('up', 'Útil 👍'),
        ('down', 'No útil 👎'),
    ], string='Calificación', index=True,
       help='Calificación dada por el usuario a la respuesta del agente')

    @api.model
    def register(self, vals):
        """
        Crea un registro de auditoría. Solo accesible desde server-side.
        El texto del mensaje no se guarda, solo su hash.
        """
        if 'input_text' in vals:
            raw = vals.pop('input_text')
            vals['input_hash'] = hashlib.sha256(raw.encode()).hexdigest()
            vals['input_length'] = len(raw)

        # Serializar listas/dicts a JSON
        for field in ('tool_calls_requested', 'tool_calls_executed', 'tool_calls_blocked'):
            if field in vals and isinstance(vals[field], (list, dict)):
                vals[field] = json.dumps(vals[field], ensure_ascii=False)

        return self.sudo().create(vals)

    def write(self, vals):
        # Solo se permite actualizar el campo feedback (calificación del usuario)
        if set(vals.keys()) - {'feedback'}:
            raise AccessError("Los registros de auditoría son de solo lectura.")
        return super().write(vals)

    def unlink(self):
        if not self.env.user.has_group('base.group_system'):
            raise AccessError("Solo el administrador puede eliminar logs de auditoría.")
        return super().unlink()
