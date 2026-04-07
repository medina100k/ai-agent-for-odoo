# -*- coding: utf-8 -*-
import logging
from datetime import timedelta

import pytz

from odoo import models, fields, api
from odoo.exceptions import AccessError

from ..services import prompt_sanitizer, context_builder, llm_client

_logger = logging.getLogger(__name__)

DAY_MAP = {
    'lunes': '0', 'martes': '1', 'miercoles': '2', 'miércoles': '2',
    'jueves': '3', 'viernes': '4', 'sabado': '5', 'sábado': '5', 'domingo': '6',
    'monday': '0', 'tuesday': '1', 'wednesday': '2',
    'thursday': '3', 'friday': '4', 'saturday': '5', 'sunday': '6',
    '0': '0', '1': '1', '2': '2', '3': '3', '4': '4', '5': '5', '6': '6',
}

WEEKDAY_INTS = {
    '0': 0, '1': 1, '2': 2, '3': 3, '4': 4, '5': 5, '6': 6,
}

FREQUENCY_OPTIONS = [
    ('once', 'Una sola vez'),
    ('daily', 'Diario'),
    ('weekly', 'Semanal'),
    ('monthly', 'Mensual'),
    ('weekdays', 'Lunes a Viernes'),
]


class AiAgentScheduledTask(models.Model):
    _name = 'ai.agent.scheduled_task'
    _description = 'Tarea programada del agente IA'
    _order = 'next_run asc'

    name = fields.Char(string='Nombre', required=True, size=200)
    user_id = fields.Many2one(
        'res.users', string='Usuario', required=True,
        ondelete='cascade', index=True,
        default=lambda self: self.env.user,
    )
    is_admin = fields.Boolean(
        string='Es administrador',
        compute='_compute_is_admin',
    )

    @api.depends_context('uid')
    def _compute_is_admin(self):
        is_admin = self.env.user.has_group('base.group_system')
        for task in self:
            task.is_admin = is_admin
    prompt = fields.Text(string='Instrucción', required=True)
    frequency = fields.Selection(
        FREQUENCY_OPTIONS, string='Frecuencia', required=True,
    )
    day_of_week = fields.Selection([
        ('0', 'Lunes'), ('1', 'Martes'), ('2', 'Miércoles'),
        ('3', 'Jueves'), ('4', 'Viernes'), ('5', 'Sábado'), ('6', 'Domingo'),
    ], string='Día de la semana')
    day_of_month = fields.Integer(string='Día del mes', default=1)
    run_at = fields.Datetime(string='Ejecutar el (UTC)', help='Solo para tareas únicas (once)')
    run_hour = fields.Integer(string='Hora', default=8)
    run_minute = fields.Integer(string='Minuto', default=0)
    timezone = fields.Char(string='Zona horaria', default=lambda self: self.env.user.tz or self.env.company.partner_id.tz or 'UTC')
    is_active = fields.Boolean(string='Activa', default=True)
    next_run = fields.Datetime(string='Próxima ejecución')
    last_run = fields.Datetime(string='Última ejecución')
    last_run_status = fields.Selection([
        ('pending', 'Pendiente'),
        ('success', 'Exitosa'),
        ('error', 'Error'),
    ], string='Estado última ejecución', default='pending')
    last_run_result = fields.Text(string='Resultado última ejecución')
    run_count = fields.Integer(string='Ejecuciones', default=0)
    max_runs = fields.Integer(
        string='Máximo de ejecuciones', default=0,
        help='0 = ilimitado',
    )
    consecutive_failures = fields.Integer(string='Fallos consecutivos', default=0)
    created_at = fields.Datetime(
        string='Creado', default=fields.Datetime.now, readonly=True,
    )

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        records.compute_next_run()
        return records

    def write(self, vals):
        res = super().write(vals)
        schedule_fields = {'frequency', 'day_of_week', 'day_of_month', 'run_hour', 'run_minute', 'timezone', 'is_active'}
        if schedule_fields & set(vals):
            self.compute_next_run()
        return res

    def compute_next_run(self):
        """Calcula la próxima ejecución en UTC."""
        for task in self:
            # Tarea única: next_run ya fue establecido por run_at, no recalcular
            if task.frequency == 'once':
                if task.run_at and not task.next_run:
                    task.next_run = task.run_at
                continue

            tz = pytz.timezone(task.timezone or 'UTC')
            now_utc = fields.Datetime.now()
            now_local = pytz.utc.localize(now_utc).astimezone(tz)

            # Próximo candidato: hoy a la hora programada
            candidate = now_local.replace(
                hour=task.run_hour, minute=task.run_minute,
                second=0, microsecond=0,
            )

            # Si ya pasó hoy, empezar desde mañana
            if candidate <= now_local:
                candidate += timedelta(days=1)

            if task.frequency == 'daily':
                pass  # candidate ya es correcto

            elif task.frequency == 'weekdays':
                # Avanzar hasta un día de semana (lunes=0 a viernes=4)
                while candidate.weekday() > 4:
                    candidate += timedelta(days=1)

            elif task.frequency == 'weekly':
                target_day = WEEKDAY_INTS.get(task.day_of_week or '0', 0)
                while candidate.weekday() != target_day:
                    candidate += timedelta(days=1)

            elif task.frequency == 'monthly':
                day = min(task.day_of_month or 1, 28)
                candidate = candidate.replace(day=day)
                if candidate <= now_local:
                    # Siguiente mes
                    if candidate.month == 12:
                        candidate = candidate.replace(year=candidate.year + 1, month=1)
                    else:
                        candidate = candidate.replace(month=candidate.month + 1)

            # Convertir a UTC para guardar
            next_run_utc = candidate.astimezone(pytz.utc).replace(tzinfo=None)
            task.next_run = next_run_utc

    @api.model
    def _cron_process_pending(self):
        """Cron: ejecuta las tareas pendientes."""
        # Advisory lock para evitar ejecución concurrente
        self.env.cr.execute("SELECT pg_try_advisory_lock(73741)")
        locked = self.env.cr.fetchone()[0]
        if not locked:
            _logger.info("Cron tareas programadas: otra instancia en ejecución, saltando.")
            return

        try:
            now = fields.Datetime.now()
            pending = self.sudo().search([
                ('is_active', '=', True),
                ('next_run', '<=', now),
                ('user_id.active', '=', True),
            ], limit=20)

            _logger.info("Cron tareas programadas: %d tareas pendientes", len(pending))

            for task in pending:
                try:
                    task._execute_single_task()
                except Exception as e:
                    _logger.error("Error en tarea programada %s: %s", task.id, e)
                    task.sudo().write({
                        'last_run': now,
                        'last_run_status': 'error',
                        'last_run_result': str(e)[:2000],
                        'consecutive_failures': task.consecutive_failures + 1,
                    })

                # Tareas únicas: desactivar tras ejecutarse
                if task.frequency == 'once':
                    task.sudo().write({'is_active': False})
                else:
                    # Recomputar próxima ejecución para tareas recurrentes
                    task.sudo().compute_next_run()

                # Auto-desactivar después de 5 fallos consecutivos
                if task.consecutive_failures >= 5:
                    task.sudo().write({'is_active': False})
                    _logger.warning(
                        "Tarea %s desactivada por 5 fallos consecutivos", task.id
                    )

                # Commit después de cada tarea para no perder progreso
                self.env.cr.commit()
        finally:
            self.env.cr.execute("SELECT pg_advisory_unlock(73741)")

    def _execute_single_task(self):
        """Ejecuta una tarea individual usando el agentic loop."""
        self.ensure_one()
        _logger.info(
            "Ejecutando tarea programada %s (user=%s): %s",
            self.id, self.user_id.login, self.name,
        )

        # Re-sanitizar el prompt almacenado (defensa en profundidad)
        sanitize_result = prompt_sanitizer.check_message(self.prompt)
        if not sanitize_result.get('safe', True):
            self.sudo().write({
                'is_active': False,
                'last_run_status': 'error',
                'last_run_result': 'Prompt bloqueado por seguridad.',
            })
            return

        # Crear environment del usuario (respeta sus permisos ORM)
        user_env = self.env(user=self.user_id.id)

        # Construir mensajes (sin historial — las tareas son autocontenidas)
        try:
            messages = context_builder.build_messages(
                env=user_env,
                user_message=self.prompt,
                history=[],
                context_record=None,
            )
            tools = context_builder.build_tools_schema(user_env)
        except Exception as e:
            _logger.exception("Error construyendo mensajes/tools para tarea %s: %s", self.id, e)
            messages = [{'role': 'user', 'content': self.prompt}]
            tools = []

        # Ejecutar agentic loop con manejo robusto de errores
        try:
            result = llm_client.run_agent_loop(
                env=user_env,
                messages=messages,
                tools=tools,
            )
        except Exception as e:
            _logger.exception("Error ejecutando agentic loop para tarea %s: %s", self.id, e)
            result = {
                'success': False,
                'reply': '',
                'error': f'Error interno: {str(e)[:200]}',
                'tool_calls_log': [],
            }

        # Protección contra resultado None o malformado
        if not result or not isinstance(result, dict):
            _logger.error("run_agent_loop devolvió resultado inválido para tarea %s: %r", self.id, result)
            result = {
                'success': False,
                'reply': '',
                'error': 'El agente no devolvió una respuesta válida.',
                'tool_calls_log': [],
            }

        # Guardar resultado
        now = fields.Datetime.now()
        new_count = self.run_count + 1
        vals = {
            'last_run': now,
            'run_count': new_count,
            'last_run_status': 'success' if result.get('success') else 'error',
            'last_run_result': (result.get('reply') or result.get('error', ''))[:2000],
            'consecutive_failures': (
                0 if result.get('success')
                else self.consecutive_failures + 1
            ),
        }

        # Verificar límite de ejecuciones
        if self.max_runs > 0 and new_count >= self.max_runs:
            vals['is_active'] = False

        self.sudo().write(vals)

        # Notificar al usuario e insertar en su historial de chat
        self._notify_user(result)
        self._append_to_chat_session(result)

    def _notify_user(self, result):
        """Envía el resultado al usuario vía mensaje de Odoo."""
        self.ensure_one()
        status = '✅' if result.get('success') else '❌'
        reply = result.get('reply') or result.get('error', 'Sin resultado')

        # Truncar para el mensaje
        if len(reply) > 1000:
            reply = reply[:1000] + '...'

        body = (
            f"<p><strong>{status} Tarea programada: {self.name}</strong></p>"
            f"<p>{reply}</p>"
        )

        # Extraer attachments si hay
        attachments = []
        for tc in result.get('tool_calls_log', []):
            try:
                import json
                res = json.loads(tc.get('result', '{}'))
                if isinstance(res, dict) and res.get('attachment_id'):
                    att = self.env['ir.attachment'].sudo().browse(res['attachment_id'])
                    if att.exists():
                        attachments.append(att.id)
                        body += (
                            f"<p>📎 <a href='/web/ai_agent/attachment/{att.id}'>"
                            f"{att.name}</a></p>"
                        )
            except Exception:
                continue

        try:
            self.env['mail.message'].sudo().create({
                'subject': f'[IA] {self.name}',
                'body': body,
                'message_type': 'notification',
                'subtype_id': self.env.ref('mail.mt_note').id,
                'partner_ids': [(4, self.user_id.partner_id.id)],
                'author_id': self.env.ref('base.partner_root').id,
            })
        except Exception as e:
            _logger.error("Error notificando tarea %s: %s", self.id, e)

        # Notificación en tiempo real via bus
        try:
            self.env['bus.bus']._sendone(
                self.user_id.partner_id,
                'ai_agent/scheduled_task_result',
                {
                    'task_id': self.id,
                    'task_name': self.name,
                    'status': 'success' if result.get('success') else 'error',
                    'preview': (result.get('reply') or result.get('error', ''))[:200],
                },
            )
        except Exception as e:
            _logger.error("Error enviando bus notification tarea %s: %s", self.id, e)

    def _append_to_chat_session(self, result):
        """
        Inserta el resultado en el historial del chat del usuario.
        Garantiza que el usuario vea la respuesta al abrir el chat,
        aunque no estuviera conectado cuando se ejecutó la tarea.
        """
        self.ensure_one()
        import json as _json
        try:
            MAX_HISTORY = 40
            Session = self.env['ai.agent.session']
            session = Session.search([
                ('user_id', '=', self.user_id.id),
                ('is_active', '=', True),
            ], limit=1)

            if not session:
                session = Session.sudo().create({
                    'user_id': self.user_id.id,
                    'session_token': Session._generate_token(self.user_id.id),
                })

            history = session.get_message_history()

            status_prefix = '✅' if result.get('success') else '❌'

            # Mensaje del "usuario" — muestra qué tarea se ejecutó
            history.append({
                'role': 'user',
                'content': f"[Tarea programada: {self.name}]\n{self.prompt}",
            })
            # Respuesta del asistente con el resultado completo
            reply = result.get('reply') or result.get('error', 'Sin resultado')
            history.append({
                'role': 'assistant',
                'content': f"{status_prefix} **Tarea programada ejecutada: {self.name}**\n\n{reply}",
            })

            if len(history) > MAX_HISTORY:
                history = history[-MAX_HISTORY:]

            session.sudo().write({
                'message_history': _json.dumps(history, ensure_ascii=False),
                'last_activity': fields.Datetime.now(),
            })
        except Exception as e:
            _logger.error("Error insertando resultado en chat (tarea %s): %s", self.id, e)
