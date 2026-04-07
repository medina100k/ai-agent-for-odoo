# -*- coding: utf-8 -*-
"""
Controller HTTP del Agente IA — Arquitectura Híbrida Asíncrona.

Pilar 1: El endpoint /web/ai_agent/chat responde INMEDIATAMENTE con un job_id
y lanza el procesamiento en un hilo background (threading.Thread).
El resultado llega al frontend via bus.bus (WebSocket).
"""
import logging
import threading
import uuid

from odoo import http
from odoo.http import request

from ..services import context_builder, llm_client, prompt_sanitizer

_logger = logging.getLogger(__name__)

AI_USER_GROUP = 'ai_agent_bridge.group_ai_user'


class AiAgentController(http.Controller):

    # ------------------------------------------------------------------
    # Endpoint principal — Chat asíncrono (Pilar 1)
    # ------------------------------------------------------------------

    @http.route('/web/ai_agent/chat', type='json', auth='user', methods=['POST'], csrf=False)
    def chat(self, message='', context_record=None, audio_data=None,
             attachment=None, active_company_id=None, allowed_company_ids=None, **kwargs):
        """
        Endpoint principal del agente IA.

        Flujo:
        1. Valida grupo ai_user
        2. STT si hay audio_data (síncrono — es rápido)
        3. Sanitiza el mensaje
        4. Obtiene sesión e historial
        5. Valida adjunto
        6. Valida API key (falla rápido antes de lanzar hilo)
        7. Genera job_id y lanza hilo background
        8. Retorna INMEDIATAMENTE {"status": "processing", "job_id": "..."}

        El resultado llega vía bus.bus → canal 'ai_agent/chat_result'
        """
        env = request.env
        _logger.info(
            "AI chat uid=%s | active_company_id=%s | allowed_company_ids=%s | session_companies=%s | env.company=%s",
            env.uid, active_company_id, allowed_company_ids,
            request.session.get('allowed_company_ids'),
            env.company.name,
        )

        # 1. Verificar autorización
        if not env.user.has_group(AI_USER_GROUP):
            return {
                'status': 'error',
                'reply': 'No tienes acceso al asistente IA. Contacta al administrador.',
            }

        # 2. Transcripción de audio STT (síncrono — Gemini responde en ~2s)
        transcription = None
        stt_error = None
        audio_attachment_url = None
        if audio_data and not message:
            try:
                transcription = llm_client.transcribe_audio(env, audio_data)
                message = transcription or ''
                # Guardar el audio como adjunto en cursor propio (thread-safe)
                try:
                    import odoo
                    clean_b64 = audio_data.split(',', 1)[1] if ',' in audio_data else audio_data
                    with odoo.modules.registry.Registry(request.db).cursor() as cr_att:
                        env_att = odoo.api.Environment(cr_att, env.uid, {})
                        att = env_att['ir.attachment'].create({
                            'name': f'voice_message_{uuid.uuid4().hex[:8]}.webm',
                            'datas': clean_b64,
                            'mimetype': 'audio/webm',
                            'res_model': 'res.users',
                            'res_id': env.uid,
                        })
                        audio_attachment_url = f'/web/content/{att.id}'
                        cr_att.commit()
                except Exception as att_err:
                    _logger.warning("No se pudo guardar audio como adjunto uid=%s: %s", env.uid, att_err)
            except Exception as e:
                _logger.error("Error STT uid=%s: %s", env.uid, e)
                stt_error = str(e)
                # Guardar el intento de audio en BD para que todos los navegadores
                # vean el historial consistente
                try:
                    session = env['ai.agent.session'].get_or_create_session(env.uid)
                    current = session.get_message_history()
                    current.append({'role': 'user', 'content': '[Nota de voz]'})
                    current.append({'role': 'assistant', 'content': f'No se pudo transcribir el audio: {stt_error}'})
                    session.save_message_history(current)
                except Exception as hist_err:
                    _logger.warning("No se pudo guardar historial de error STT uid=%s: %s", env.uid, hist_err)
                return {
                    'status': 'error',
                    'reply': f'No se pudo transcribir el audio: {stt_error}',
                }

        # Si no hay mensaje ni adjunto, rechazar
        has_attachment = bool(attachment and attachment.get('data_b64'))
        if not message and not has_attachment:
            return {'status': 'error', 'reply': 'Mensaje vacío. Escribe algo para comenzar.'}

        # 3. Sanitizar mensaje (protección contra prompt injection)
        # Solo sanitizar si hay texto — adjunto sin texto es válido
        san_result = prompt_sanitizer.check_message(message) if message else {'safe': True}
        if not san_result.get('safe', True):
            # Registrar intento de injection en auditoría
            try:
                env['ai.agent.log'].register({
                    'user_id': env.uid,
                    'input_text': message,
                    'prompt_injection_detected': True,
                    'injection_pattern': san_result.get('pattern', ''),
                    'status': 'blocked_injection',
                })
            except Exception as log_err:
                _logger.error("No se pudo registrar intento de injection uid=%s: %s", env.uid, log_err)
            return {
                'status': 'error',
                'reply': 'Tu mensaje fue bloqueado por el filtro de seguridad.',
            }

        # 4. Leer historial SIN lock (get_active_session_for_reading).
        #    NO usar get_or_create_session aquí — ese método usa FOR UPDATE SKIP LOCKED
        #    y si hay un lock concurrente crea sesión nueva vacía, borrando el contexto.
        #    La sesión se crea/actualiza en el hilo background después de obtener la respuesta.
        try:
            session = env['ai.agent.session'].get_active_session_for_reading(env.uid)
            history = session.get_message_history() if session else []
        except Exception as e:
            _logger.error("Error obteniendo historial uid=%s: %s", env.uid, e)
            history = []

        # 5. Validar adjunto si viene (Pilar 5)
        attachment_info = None
        if has_attachment:
            mime = attachment.get('mime_type', 'application/octet-stream')
            allowed_mimes = {
                'image/jpeg', 'image/jpg', 'image/png',
                'application/pdf',
            }
            data_b64 = attachment.get('data_b64', '')
            # Validar tamaño: base64 ~= 4/3 del original, 10MB = ~13.6MB base64
            MAX_B64_LEN = 14_000_000
            if mime not in allowed_mimes:
                _logger.warning("Tipo MIME no permitido: %s (uid=%s)", mime, env.uid)
                return {'status': 'error', 'reply': f'Tipo de archivo no permitido: {mime}. Solo PDF, JPG o PNG.'}
            elif len(data_b64) > MAX_B64_LEN:
                return {'status': 'error', 'reply': 'El archivo supera el límite de 10 MB.'}
            else:
                attachment_info = {
                    'name': attachment.get('name', 'archivo'),
                    'data_b64': data_b64,
                    'mime_type': mime,
                }

        # 6. Validar que haya API key configurada antes de lanzar el hilo
        try:
            api_key = env['ir.config_parameter'].sudo().get_param('ai_agent.llm_api_key', default='')
            if not api_key:
                return {
                    'status': 'error',
                    'reply': 'El agente IA no está configurado. Contacta al administrador para configurar la API key.',
                }
        except Exception as cfg_err:
            _logger.error("Error verificando API key uid=%s: %s", env.uid, cfg_err)

        # 7. Generar job_id único para correlacionar el resultado en el frontend
        job_id = str(uuid.uuid4())

        # Capturar db y uid ANTES de lanzar el hilo
        # (el request no estará disponible en el hilo background)
        db = request.db
        uid = env.uid
        # Capturar el contexto de empresa activa.
        # Prioridad:
        # 1) active_company_id enviado explícitamente por el frontend (company service de OWL)
        # 2) allowed_company_ids enviado por el frontend
        # 3) env.context (contexto del request HTTP)
        # 4) sesión HTTP
        # 5) empresa del usuario como fallback
        odoo_context = {
            k: v for k, v in (env.context or {}).items()
            if k in ('lang', 'tz')
        }
        try:
            # Obtener IDs de companies existentes para filtrar referencias a companies borradas
            existing_company_ids = set(env['res.company'].sudo().search([]).ids)

            def _sanitize_companies(ids):
                """Filtra IDs de companies inexistentes para evitar MissingError en el hilo."""
                valid = [int(c) for c in ids if int(c) in existing_company_ids]
                return valid or [env.company.id]

            if active_company_id:
                active_id = int(active_company_id)
                if active_id not in existing_company_ids:
                    # La empresa activa fue borrada — usar la empresa del usuario
                    _logger.warning(
                        "active_company_id=%s no existe (uid=%s), usando empresa del usuario",
                        active_company_id, uid,
                    )
                    active_id = env.company.id
                companies = [active_id]
                if allowed_company_ids:
                    rest = [int(c) for c in allowed_company_ids
                            if int(c) != active_id and int(c) in existing_company_ids]
                    companies += rest
                odoo_context['allowed_company_ids'] = companies
            elif allowed_company_ids:
                odoo_context['allowed_company_ids'] = _sanitize_companies(allowed_company_ids)
            else:
                ctx_companies = (env.context or {}).get('allowed_company_ids')
                if ctx_companies:
                    odoo_context['allowed_company_ids'] = _sanitize_companies(ctx_companies)
                else:
                    session_companies = request.session.get('allowed_company_ids')
                    odoo_context['allowed_company_ids'] = (
                        _sanitize_companies(session_companies) if session_companies
                        else env.companies.ids or [env.company.id]
                    )
        except Exception:
            odoo_context['allowed_company_ids'] = [env.company.id]

        # 8. Lanzar hilo background — THREAD SAFE (usa cursor propio)
        thread = threading.Thread(
            target=llm_client.run_agent_background,
            args=(db, uid, message or (f"[Archivo adjunto: {attachment_info['name']}]" if attachment_info else "[Archivo adjunto]"),
                  history, job_id),
            kwargs={
                'context_record': context_record,
                'attachment': attachment_info,
                'is_voice_message': bool(transcription),
                'audio_attachment_url': audio_attachment_url,
                'odoo_context': odoo_context,
            },
            daemon=True,
            name=f'ai-agent-{job_id[:8]}',
        )
        thread.start()

        # 9. Retornar INMEDIATAMENTE — el input del usuario queda libre
        result = {'status': 'processing', 'job_id': job_id}
        if transcription:
            result['transcription'] = transcription
        if audio_attachment_url:
            result['audio_attachment_url'] = audio_attachment_url
        return result

    # ------------------------------------------------------------------
    # Historial de conversación
    # ------------------------------------------------------------------

    @http.route('/web/ai_agent/history', type='json', auth='user', methods=['POST'], csrf=False)
    def get_history(self, **kwargs):
        """Devuelve el historial de mensajes de la sesión activa del usuario."""
        env = request.env

        if not env.user.has_group(AI_USER_GROUP):
            return {'messages': []}

        try:
            uid = env.uid
            # 1. Buscar sesión activa (dentro del TTL)
            session = env['ai.agent.session'].get_active_session_for_reading(uid)

            # 2. Si no hay sesión activa, buscar la sesión más reciente
            #    aunque esté expirada — para no perder el historial en pantalla
            if not session:
                session = env['ai.agent.session'].search(
                    [('user_id', '=', uid)],
                    order='last_activity desc',
                    limit=1,
                )

            if not session:
                return {'messages': []}

            messages = session.get_message_history()
            # Devolver solo mensajes user/assistant (no mensajes internos "tool")
            clean = [m for m in messages if m.get('role') in ('user', 'assistant')]

            # Enriquecer con feedback y timestamp desde BD (persiste entre dispositivos)
            log_ids = [m['log_id'] for m in clean if m.get('log_id')]
            if log_ids:
                logs = env['ai.agent.log'].sudo().search_read(
                    [('id', 'in', log_ids), ('user_id', '=', uid)],
                    ['id', 'feedback', 'timestamp'],
                )
                feedback_map = {l['id']: l['feedback'] for l in logs}
                # timestamp del log en ISO UTC (para que el cliente convierta a hora local)
                ts_map = {
                    l['id']: l['timestamp'].strftime('%Y-%m-%dT%H:%M:%SZ')
                    for l in logs if l.get('timestamp')
                }
                for m in clean:
                    lid = m.get('log_id')
                    if lid:
                        if feedback_map.get(lid):
                            m['feedback'] = feedback_map[lid]
                        # Poner timestamp_utc si el mensaje no lo tiene aún
                        if not m.get('timestamp_utc') and ts_map.get(lid):
                            m['timestamp_utc'] = ts_map[lid]

            # Propagar timestamp de cada assistant al user que le precede (mismo intercambio)
            for i, m in enumerate(clean):
                if m.get('role') == 'assistant' and m.get('timestamp_utc'):
                    if i > 0 and clean[i - 1].get('role') == 'user' and not clean[i - 1].get('timestamp_utc'):
                        clean[i - 1]['timestamp_utc'] = m['timestamp_utc']

            _logger.info("get_history uid=%s → %d mensajes", uid, len(clean))
            return {'messages': clean}
        except Exception as e:
            _logger.error("Error obteniendo historial uid=%s: %s", env.uid, e)
            return {'messages': []}

    # ------------------------------------------------------------------
    # Calificación de respuestas (👍 / 👎)
    # ------------------------------------------------------------------

    @http.route('/web/ai_agent/feedback', type='json', auth='user', methods=['POST'], csrf=False)
    def submit_feedback(self, log_id=None, value=None, **kwargs):
        """
        Guarda la calificación del usuario para una respuesta del agente.
        Solo puede calificar sus propios logs.
        value: 'up' | 'down' | null (para quitar la calificación)
        """
        env = request.env

        if not env.user.has_group(AI_USER_GROUP):
            return {'status': 'error'}

        if not log_id or value not in ('up', 'down', None):
            return {'status': 'error', 'reason': 'Parámetros inválidos'}

        try:
            log = env['ai.agent.log'].sudo().search([
                ('id', '=', log_id),
                ('user_id', '=', env.uid),
            ], limit=1)
            if not log:
                return {'status': 'error', 'reason': 'Log no encontrado'}
            log.write({'feedback': value})
            return {'status': 'ok'}
        except Exception as e:
            _logger.error("Error guardando feedback uid=%s log_id=%s: %s", env.uid, log_id, e)
            return {'status': 'error'}

    # ------------------------------------------------------------------
    # Invalidar sesión (Nueva conversación)
    # ------------------------------------------------------------------

    @http.route('/web/ai_agent/session/invalidate', type='json', auth='user',
                methods=['POST'], csrf=False)
    def invalidate_session(self, **kwargs):
        """Invalida la sesión activa del usuario y limpia el historial."""
        env = request.env

        if not env.user.has_group(AI_USER_GROUP):
            return {'status': 'error'}

        try:
            sessions = env['ai.agent.session'].search([
                ('user_id', '=', env.uid),
                ('is_active', '=', True),
            ])
            sessions.invalidate_session()
            return {'status': 'ok'}
        except Exception as e:
            _logger.error("Error invalidando sesión uid=%s: %s", env.uid, e)
            return {'status': 'error'}
