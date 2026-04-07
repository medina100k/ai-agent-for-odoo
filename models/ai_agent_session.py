# -*- coding: utf-8 -*-
import hashlib
import json
import logging
import secrets
from datetime import timedelta

import odoo

from odoo import models, fields, api
from odoo.exceptions import AccessError

_logger = logging.getLogger(__name__)


class AiAgentSession(models.Model):
    _name = 'ai.agent.session'
    _description = 'Sesión de usuario con el agente IA'
    _order = 'last_activity desc'

    user_id = fields.Many2one(
        'res.users',
        string='Usuario',
        required=True,
        ondelete='cascade',
        index=True,
    )
    session_token = fields.Char(
        string='Token de sesión',
        required=True,
        readonly=True,
    )
    created_at = fields.Datetime(
        string='Creado',
        default=fields.Datetime.now,
        readonly=True,
    )
    last_activity = fields.Datetime(
        string='Última actividad',
        default=fields.Datetime.now,
    )
    is_active = fields.Boolean(
        string='Activa',
        default=True,
    )
    ttl_hours = fields.Integer(
        string='TTL (horas)',
        default=24,
        readonly=True,
    )
    message_history = fields.Text(
        string='Historial de mensajes',
        default='[]',
        help='Historial de la conversación en formato JSON (solo user/assistant).',
    )

    @api.model
    def _generate_token(self, uid):
        """Genera un token opaco derivado del uid y un salt aleatorio."""
        salt = secrets.token_hex(16)
        raw = f"psi-{uid}-{salt}"
        token = hashlib.sha256(raw.encode()).hexdigest()[:32]
        return f"psi-{uid}-{token}"

    @api.model
    def get_or_create_session(self, uid):
        """
        Obtiene la sesión activa del usuario o crea una nueva.
        Solo el propio usuario puede acceder a su sesión.

        Usa SELECT FOR UPDATE para evitar race conditions cuando múltiples
        requests llegan simultáneamente (ej: cargar historial + enviar mensaje).
        """
        if self.env.uid != uid and not self.env.user.has_group('base.group_system'):
            raise AccessError("No puedes acceder a la sesión de otro usuario.")

        ttl_hours = int(self.env['ir.config_parameter'].sudo().get_param(
            'ai_agent.session_ttl_hours', default=24
        ))
        expiry = fields.Datetime.now() - timedelta(hours=ttl_hours)

        # Lock a nivel de fila con timeout de 3s.
        # SAVEPOINT permite recuperar la transacción si el lock expira.
        row = None
        try:
            self.env.cr.execute("SAVEPOINT session_lock")
            self.env.cr.execute("SET LOCAL lock_timeout = '3s'")
            self.env.cr.execute("""
                SELECT id FROM ai_agent_session
                WHERE user_id = %s AND is_active = TRUE AND last_activity >= %s
                ORDER BY id DESC
                LIMIT 1
                FOR UPDATE
            """, (uid, expiry))
            row = self.env.cr.fetchone()
        except Exception:
            # Timeout de lock: revertir al savepoint y continuar sin lock
            _logger.warning("get_or_create_session: lock timeout para uid=%s, continuando sin lock", uid)
            self.env.cr.execute("ROLLBACK TO SAVEPOINT session_lock")

        if row:
            session = self.browse(row[0])
            session.last_activity = fields.Datetime.now()
            return session

        # No hay sesión activa válida — crear una nueva
        # Primero, obtener el historial de la sesión más reciente (aunque esté expirada)
        previous_history = '[]'
        previous_session = self.search(
            [('user_id', '=', uid)],
            order='id desc',
            limit=1,
        )
        if previous_session and previous_session.message_history:
            previous_history = previous_session.message_history

        # Invalidar sesiones anteriores del usuario (sin borrar historial)
        old_sessions = self.search([('user_id', '=', uid), ('is_active', '=', True)])
        old_sessions.write({'is_active': False})

        # Crear nueva sesión con el historial migrado
        new_session = self.create({
            'user_id': uid,
            'session_token': self._generate_token(uid),
            'ttl_hours': ttl_hours,
            'message_history': previous_history,
        })
        return new_session

    def get_message_history(self) -> list:
        """Retorna el historial de mensajes como lista de dicts."""
        self.ensure_one()
        try:
            history = json.loads(self.message_history or '[]')
            if not isinstance(history, list):
                return []
            return history
        except (json.JSONDecodeError, TypeError):
            return []

    def save_message_history(self, messages: list):
        """Guarda el historial de mensajes."""
        self.ensure_one()
        self.write({
            'message_history': json.dumps(messages, ensure_ascii=False),
            'last_activity': fields.Datetime.now(),
        })

    @api.model
    def get_active_session_for_reading(self, uid):
        """
        Obtiene la sesión activa del usuario SIN lock (solo lectura).
        Usado por get_history — no necesita FOR UPDATE porque no escribe.
        Retorna la sesión o None si no existe.
        """
        if self.env.uid != uid and not self.env.user.has_group('base.group_system'):
            raise AccessError("No puedes acceder a la sesión de otro usuario.")

        ttl_hours = int(self.env['ir.config_parameter'].sudo().get_param(
            'ai_agent.session_ttl_hours', default=24
        ))
        expiry = fields.Datetime.now() - timedelta(hours=ttl_hours)

        return self.search([
            ('user_id', '=', uid),
            ('is_active', '=', True),
            ('last_activity', '>=', expiry),
        ], order='id desc', limit=1)

    @api.model
    def get_session_for_writing(self, uid):
        """
        Obtiene la sesión activa del usuario con FOR UPDATE (bloqueo exclusivo).
        Usado SOLO cuando se va a escribir el historial en un hilo background.

        A diferencia de get_or_create_session:
        - Usa FOR UPDATE (bloqueante, no SKIP LOCKED) → espera si hay lock en vez
          de crear una sesión nueva vacía.
        - Si no hay sesión activa, crea una nueva (con historial de la anterior).

        Solo debe llamarse dentro de un cursor propio (cr_hist) en el hilo background.
        """
        if self.env.uid != uid and not self.env.user.has_group('base.group_system'):
            raise AccessError("No puedes acceder a la sesión de otro usuario.")

        ttl_hours = int(self.env['ir.config_parameter'].sudo().get_param(
            'ai_agent.session_ttl_hours', default=24
        ))
        expiry = fields.Datetime.now() - timedelta(hours=ttl_hours)

        self.env.cr.execute("""
            SELECT id FROM ai_agent_session
            WHERE user_id = %s AND is_active = TRUE AND last_activity >= %s
            ORDER BY id DESC
            LIMIT 1
            FOR UPDATE
        """, (uid, expiry))
        row = self.env.cr.fetchone()

        if row:
            return self.browse(row[0])

        # No hay sesión activa — crear una nueva heredando el historial anterior
        previous_history = '[]'
        prev = self.search([('user_id', '=', uid)], order='id desc', limit=1)
        if prev and prev.message_history:
            previous_history = prev.message_history

        old_active = self.search([('user_id', '=', uid), ('is_active', '=', True)])
        old_active.write({'is_active': False})

        return self.create({
            'user_id': uid,
            'session_token': self._generate_token(uid),
            'ttl_hours': ttl_hours,
            'message_history': previous_history,
        })

    def invalidate_session(self):
        """
        Invalida la sesión actual del usuario y limpia el historial.
        Se usa cuando el usuario explícitamente quiere "Nueva conversación".
        """
        for record in self:
            if self.env.uid != record.user_id.id and not self.env.user.has_group('base.group_system'):
                raise AccessError("No puedes invalidar la sesión de otro usuario.")
            record.is_active = False
            # Solo borrar historial cuando el usuario lo solicita explícitamente
            record.message_history = '[]'

    @api.model
    def cleanup_expired_sessions(self):
        """Cron job: elimina sesiones expiradas."""
        ttl_hours = int(self.env['ir.config_parameter'].sudo().get_param(
            'ai_agent.session_ttl_hours', default=24
        ))
        expiry = fields.Datetime.now() - timedelta(hours=ttl_hours)
        expired = self.search([
            '|',
            ('last_activity', '<', expiry),
            ('is_active', '=', False),
        ])
        expired.unlink()

    # ------------------------------------------------------------------
    # Pilar 6 — Agente Proactivo: análisis autónomo del ERP
    # ------------------------------------------------------------------

    @api.model
    def run_proactive_analysis(self):
        """
        Cron job: analiza el estado del ERP de forma autónoma y empuja
        alertas proactivas a los usuarios relevantes via bus.bus.

        Análisis que realiza:
        1. Cotizaciones vencidas (sale.order draft/sent con validity_date pasada)
        2. Stock crítico (productos con qty_available <= 0)
        3. Facturas por vencer en los próximos N días (out_invoice sin pagar)

        Los umbrales son configurables via ir.config_parameter.
        """
        params = self.env['ir.config_parameter'].sudo()

        # Verificar si el análisis proactivo está habilitado
        enabled = params.get_param('ai_agent.proactive_enabled', default='True')
        if enabled.lower() not in ('true', '1', 'yes'):
            return

        # Leer umbrales configurables
        invoice_days_warning = int(
            params.get_param('ai_agent.proactive_invoice_days_warning', default='3')
        )
        stale_quote_days = int(
            params.get_param('ai_agent.proactive_days_stale_quote', default='7')
        )

        alerts = []

        try:
            alerts += self._check_expired_quotations(stale_quote_days)
        except Exception as e:
            _logger.error("Proactive: error en cotizaciones vencidas: %s", e)

        try:
            alerts += self._check_critical_stock()
        except Exception as e:
            _logger.error("Proactive: error en stock crítico: %s", e)

        try:
            alerts += self._check_upcoming_invoices(invoice_days_warning)
        except Exception as e:
            _logger.error("Proactive: error en facturas por vencer: %s", e)

        if not alerts:
            _logger.info("Proactive analysis: sin alertas que notificar.")
            return

        _logger.info("Proactive analysis: %d alerta(s) detectadas.", len(alerts))
        self._push_proactive_alerts(alerts)

    @api.model
    def _check_expired_quotations(self, stale_days: int) -> list:
        """Detecta cotizaciones vencidas o sin actividad reciente."""
        alerts = []
        now = fields.Datetime.now()
        stale_limit = now - timedelta(days=stale_days)

        # Cotizaciones con validity_date pasada
        expired = self.env['sale.order'].sudo().search([
            ('state', 'in', ('draft', 'sent')),
            ('validity_date', '<', now.date()),
            ('company_id', '=', self.env.company.id),
        ], limit=50)

        for order in expired:
            responsible = order.user_id or self.env.ref('base.user_admin', raise_if_not_found=False)
            if not responsible:
                continue
            alerts.append({
                'type': 'expired_quotation',
                'severity': 'warning',
                'user_id': responsible.id,
                'partner_id': responsible.partner_id.id,
                'message': (
                    f"⚠️ **Cotización vencida:** [{order.name}] para "
                    f"**{order.partner_id.name}** venció el "
                    f"{order.validity_date}. Requiere acción."
                ),
                'record_model': 'sale.order',
                'record_id': order.id,
            })

        # Cotizaciones sin actividad hace más de stale_days días (sin validity_date)
        stale = self.env['sale.order'].sudo().search([
            ('state', 'in', ('draft', 'sent')),
            ('validity_date', '=', False),
            ('write_date', '<', stale_limit),
            ('company_id', '=', self.env.company.id),
        ], limit=50)

        for order in stale:
            responsible = order.user_id or self.env.ref('base.user_admin', raise_if_not_found=False)
            if not responsible:
                continue
            alerts.append({
                'type': 'stale_quotation',
                'severity': 'info',
                'user_id': responsible.id,
                'partner_id': responsible.partner_id.id,
                'message': (
                    f"ℹ️ **Cotización sin actividad:** [{order.name}] para "
                    f"**{order.partner_id.name}** lleva más de {stale_days} días "
                    f"sin modificarse. ¿Requiere seguimiento?"
                ),
                'record_model': 'sale.order',
                'record_id': order.id,
            })

        return alerts

    @api.model
    def _check_critical_stock(self) -> list:
        """Detecta productos con stock en 0 o negativo."""
        alerts = []
        stock_env = self.env.get('stock.warehouse')
        if stock_env is None:
            return alerts  # Módulo stock no instalado

        critical = self.env['product.product'].sudo().search_read(
            [
                ('is_storable', '=', True),  # Solo productos almacenables (Odoo 18)
                ('qty_available', '<=', 0),
                ('active', '=', True),
                ('company_id', 'in', (False, self.env.company.id)),
            ],
            ['id', 'display_name', 'qty_available', 'responsible_id'],
            limit=30,
        )

        # Buscar al responsable de almacén (primer usuario con el grupo)
        warehouse_users = self.env['res.users'].sudo().search([
            ('groups_id.category_id.name', '=', 'Inventory'),
            ('active', '=', True),
        ], limit=1)
        fallback_admin = self.env.ref('base.user_admin', raise_if_not_found=False)

        for prod in critical:
            responsible_id = prod.get('responsible_id') and prod['responsible_id'][0]
            if not responsible_id:
                responsible_id = warehouse_users.id if warehouse_users else (fallback_admin.id if fallback_admin else None)
            if not responsible_id:
                continue

            responsible = self.env['res.users'].sudo().browse(responsible_id)
            if not responsible.exists() or not responsible.partner_id:
                continue

            qty = prod['qty_available']
            alerts.append({
                'type': 'critical_stock',
                'severity': 'danger',
                'user_id': responsible.id,
                'partner_id': responsible.partner_id.id,
                'message': (
                    f"🔴 **Stock crítico:** **{prod['display_name']}** "
                    f"tiene **{qty:.0f} unidades** disponibles. "
                    f"Revisar y reponer urgente."
                ),
                'record_model': 'product.product',
                'record_id': prod['id'],
            })

        return alerts

    @api.model
    def _check_upcoming_invoices(self, days_warning: int) -> list:
        """Detecta facturas de venta próximas a vencer sin pagar."""
        alerts = []
        account_env = self.env.get('account.move')
        if account_env is None:
            return alerts  # Módulo account no instalado

        now = fields.Datetime.now()
        deadline = (now + timedelta(days=days_warning)).date()

        upcoming = self.env['account.move'].sudo().search_read(
            [
                ('move_type', '=', 'out_invoice'),
                ('state', '=', 'posted'),
                ('payment_state', 'in', ('not_paid', 'partial')),
                ('invoice_date_due', '<=', str(deadline)),
                ('invoice_date_due', '>=', str(now.date())),
            ],
            ['id', 'name', 'partner_id', 'amount_residual', 'invoice_date_due',
             'currency_id', 'invoice_user_id'],
            limit=30,
        )

        # Responsable de contabilidad (fallback a admin)
        accounting_users = self.env['res.users'].sudo().search([
            ('groups_id.category_id.name', '=', 'Accounting'),
            ('active', '=', True),
        ], limit=1)
        fallback_admin = self.env.ref('base.user_admin', raise_if_not_found=False)

        for inv in upcoming:
            responsible_id = inv.get('invoice_user_id') and inv['invoice_user_id'][0]
            if not responsible_id:
                responsible_id = accounting_users.id if accounting_users else (fallback_admin.id if fallback_admin else None)
            if not responsible_id:
                continue

            responsible = self.env['res.users'].sudo().browse(responsible_id)
            if not responsible.exists() or not responsible.partner_id:
                continue

            partner_name = inv['partner_id'][1] if inv.get('partner_id') else 'cliente desconocido'
            currency = inv['currency_id'][1] if inv.get('currency_id') else ''
            amount = inv.get('amount_residual', 0)
            due_date = inv.get('invoice_date_due', '')

            alerts.append({
                'type': 'upcoming_invoice',
                'severity': 'warning',
                'user_id': responsible.id,
                'partner_id': responsible.partner_id.id,
                'message': (
                    f"💰 **Factura por vencer:** [{inv['name']}] de **{partner_name}** "
                    f"vence el **{due_date}**. Saldo pendiente: "
                    f"**{amount:,.2f} {currency}**."
                ),
                'record_model': 'account.move',
                'record_id': inv['id'],
            })

        return alerts

    @api.model
    def _push_proactive_alerts(self, alerts: list):
        """
        Empuja las alertas a los usuarios relevantes via bus.bus y correo electrónico.
        Agrupa alertas por usuario para no saturar el canal.
        """
        params = self.env['ir.config_parameter'].sudo()
        send_email = params.get_param('ai_agent.proactive_send_email', default='True')
        email_enabled = send_email.lower() in ('true', '1', 'yes')

        # Agrupar alertas por partner_id
        by_partner = {}
        for alert in alerts:
            pid = alert.get('partner_id')
            if not pid:
                continue
            by_partner.setdefault(pid, []).append(alert)

        db = self.env.cr.dbname

        for partner_id, partner_alerts in by_partner.items():
            try:
                count = len(partner_alerts)
                messages_text = '\n\n'.join(a['message'] for a in partner_alerts)
                summary = (
                    f"🤖 **Análisis proactivo del sistema** ({count} alerta(s) detectada(s)):\n\n"
                    f"{messages_text}"
                )

                # Usar cursor separado (aislado del cursor del cron)
                with odoo.modules.registry.Registry(db).cursor() as cr_bus:
                    env_bus = odoo.api.Environment(cr_bus, self.env.uid, {})
                    partner = env_bus['res.partner'].browse(partner_id)
                    if not partner.exists():
                        continue

                    # 1. Notificación en tiempo real via bus.bus (si el usuario está online)
                    env_bus['bus.bus']._sendone(
                        partner,
                        'ai_agent/chat_result',
                        {
                            'job_id': f'proactive-{partner_id}',
                            'reply': summary,
                            'attachments': [],
                            'type': 'proactive_alert',
                        },
                    )

                    # 2. Correo electrónico (siempre, incluso si el usuario no está online)
                    if email_enabled and partner.email:
                        self._send_proactive_email(env_bus, partner, partner_alerts, count)

                    cr_bus.commit()
                    _logger.info(
                        "Proactive: %d alerta(s) enviadas a partner_id=%s (email=%s)",
                        count, partner_id, email_enabled and bool(partner.email),
                    )
            except Exception as e:
                _logger.error(
                    "Proactive: error enviando alertas a partner_id=%s: %s", partner_id, e
                )

    @api.model
    def _send_proactive_email(self, env, partner, alerts: list, count: int):
        """Envía un correo HTML con el resumen de alertas proactivas al usuario."""
        from datetime import datetime

        now_str = datetime.now().strftime('%d/%m/%Y %H:%M')

        # Mapeo de severidad → color de borde HTML
        severity_color = {
            'danger': '#dc3545',
            'warning': '#ffc107',
            'info': '#0dcaf0',
        }

        # Construir filas HTML de alertas
        rows_html = ''
        for alert in alerts:
            color = severity_color.get(alert.get('severity', 'info'), '#6c757d')
            # Convertir markdown básico (**texto**) a <strong>
            import re
            msg = re.sub(r'\*\*(.+?)\*\*', r'<strong>\1</strong>', alert['message'])
            rows_html += (
                f'<tr><td style="padding:10px 14px;border-left:4px solid {color};'
                f'background:#fafafa;margin-bottom:8px;display:block;">'
                f'{msg}</td></tr>'
            )

        company = env['res.company'].sudo().search([], limit=1)
        company_name = company.name if company else 'la empresa'

        body_html = f"""
<div style="font-family:Arial,sans-serif;max-width:640px;margin:0 auto;">
  <div style="background:#714B67;padding:20px 24px;border-radius:6px 6px 0 0;">
    <h2 style="color:#fff;margin:0;font-size:18px;">
      🤖 Análisis Proactivo — {company_name}
    </h2>
    <p style="color:#e8d5e8;margin:4px 0 0;font-size:13px;">{now_str}</p>
  </div>
  <div style="background:#fff;border:1px solid #e0e0e0;border-top:none;
              padding:20px 24px;border-radius:0 0 6px 6px;">
    <p style="color:#444;margin:0 0 16px;">
      El agente IA detectó <strong>{count} alerta(s)</strong> que requieren tu atención:
    </p>
    <table style="width:100%;border-collapse:collapse;border-spacing:0 8px;">
      {rows_html}
    </table>
    <hr style="border:none;border-top:1px solid #eee;margin:20px 0;">
    <p style="color:#999;font-size:12px;margin:0;">
      Este correo fue generado automáticamente por el Agente IA de {company_name}.
      Puedes ajustar los umbrales desde <em>Ajustes → Parámetros del sistema</em>
      (claves <code>ai_agent.proactive_*</code>).
    </p>
  </div>
</div>
"""

        try:
            mail = env['mail.mail'].sudo().create({
                'subject': f'[Agente IA] {count} alerta(s) detectada(s) — {now_str}',
                'body_html': body_html,
                'email_to': partner.email,
                'author_id': env.ref('base.partner_root').id,
                'auto_delete': True,
            })
            mail.send(raise_exception=False)
        except Exception as e:
            _logger.error("Proactive: error enviando email a %s: %s", partner.email, e)
