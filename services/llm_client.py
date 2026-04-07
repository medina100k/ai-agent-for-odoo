# -*- coding: utf-8 -*-
"""
Cliente HTTP para APIs de LLM (Gemini / OpenAI-compatible).
Implementa el Agentic Loop: envía mensajes al LLM, ejecuta tool_calls
localmente, y re-envía los resultados hasta obtener una respuesta final.

Soporta cualquier API compatible con el formato OpenAI chat/completions:
- Google Gemini (default): generativelanguage.googleapis.com
- OpenAI: api.openai.com
- Anthropic (via proxy compatible)
- Cualquier servidor local compatible (Ollama, LM Studio, etc.)

Pilar 1 — UX Asíncrona:
  run_agent_background() corre en un hilo con cursor propio.
  Garantiza cierre del cursor en finally (evita conexiones zombie).
  Empuja resultado vía bus.bus → frontend lo recibe sin polling.
"""
import base64
import json
import logging
import time
from datetime import datetime, timezone

import requests

import odoo

from . import context_builder, tool_executor

_logger = logging.getLogger(__name__)

MAX_ITERATIONS = 10
REQUEST_TIMEOUT = 60  # segundos


# ---------------------------------------------------------------------------
# Configuración del LLM
# ---------------------------------------------------------------------------

def _get_llm_config(env) -> dict:
    """Lee la configuración del LLM desde ir.config_parameter."""
    params = env['ir.config_parameter'].sudo()
    return {
        'api_key': params.get_param('ai_agent.llm_api_key', default=''),
        'model': params.get_param('ai_agent.llm_model', default='gemini-2.5-flash'),
        'base_url': params.get_param(
            'ai_agent.llm_base_url',
            default='https://generativelanguage.googleapis.com/v1beta/openai',
        ).rstrip('/'),
    }


# ---------------------------------------------------------------------------
# Llamada HTTP al LLM
# ---------------------------------------------------------------------------

def _call_llm(config: dict, messages: list, tools: list = None) -> dict:
    """
    Hace una llamada HTTP POST al endpoint chat/completions.
    Reintenta automáticamente en caso de rate limit (429) con backoff exponencial.

    Returns:
        Dict con la respuesta parseada del LLM.
    Raises:
        Exception con mensaje descriptivo si falla tras todos los reintentos.
    """
    url = f"{config['base_url']}/chat/completions"
    headers = {
        'Content-Type': 'application/json',
        'Authorization': f"Bearer {config['api_key']}",
    }

    body = {
        'model': config['model'],
        'messages': messages,
    }
    if tools:
        body['tools'] = tools
        body['tool_choice'] = 'auto'

    max_retries = 3
    base_wait = 5  # segundos

    for attempt in range(max_retries + 1):
        response = requests.post(
            url,
            headers=headers,
            json=body,
            timeout=REQUEST_TIMEOUT,
        )

        if response.status_code == 200:
            return response.json()

        if response.status_code in (429, 503) and attempt < max_retries:
            # Respetar Retry-After si Gemini/OpenAI lo envía, sino backoff exponencial
            retry_after = response.headers.get('Retry-After')
            wait = int(retry_after) if retry_after and retry_after.isdigit() \
                   else base_wait * (2 ** attempt)
            _logger.warning(
                "Error transitorio (%d) en intento %d/%d — esperando %ds",
                response.status_code, attempt + 1, max_retries, wait,
            )
            time.sleep(wait)
            continue

        # Error no recuperable
        error_detail = ''
        try:
            error_detail = response.json().get('error', {}).get('message', response.text)
        except Exception:
            error_detail = response.text[:500]
        raise Exception(
            f"Error del LLM (HTTP {response.status_code}): {error_detail}"
        )

    raise Exception("Rate limit del LLM: se agotaron los reintentos. Intenta en unos segundos.")


# ---------------------------------------------------------------------------
# Agentic Loop síncrono (se usa dentro de run_agent_background)
# ---------------------------------------------------------------------------

def run_agent_loop(env, messages: list, tools: list = None) -> dict:
    """
    Agentic Loop: envía mensajes al LLM y ejecuta tool_calls iterativamente.

    Flujo:
    1. Enviar historial + tools al LLM
    2. Si el LLM responde con tool_calls → ejecutar cada una localmente
    3. Añadir resultados al historial como mensajes rol "tool"
    4. Volver al paso 1
    5. Cuando el LLM responde con texto (sin tool_calls) → retornar

    Args:
        env: Odoo environment del usuario (SIN sudo)
        messages: Lista de mensajes [{role, content}, ...]
        tools: Lista de tools en formato OpenAI function calling

    Returns:
        {
            'success': bool,
            'reply': str,
            'tool_calls_log': list,  # registro de todas las tools ejecutadas
            'iterations': int,
            'total_time_ms': int,
            'error': str o None,
            'token_usage': {'prompt_tokens': int, 'completion_tokens': int, 'total_tokens': int},
        }
    """
    config = _get_llm_config(env)

    if not config['api_key']:
        return {
            'success': False,
            'reply': '',
            'tool_calls_log': [],
            'iterations': 0,
            'total_time_ms': 0,
            'error': 'El agente IA no está configurado. Falta la API key del LLM.',
            'token_usage': {'prompt_tokens': 0, 'completion_tokens': 0, 'total_tokens': 0},
        }

    start_time = time.time()
    tool_calls_log = []
    iteration = 0
    empty_nudges = 0  # contador de nudges por respuesta vacía — máx 2
    token_usage = {'prompt_tokens': 0, 'completion_tokens': 0, 'total_tokens': 0}

    while iteration < MAX_ITERATIONS:
        iteration += 1
        _logger.info("Agentic loop iteración %d para uid=%s", iteration, env.uid)

        # --- Paso A: Llamar al LLM ---
        try:
            llm_response = _call_llm(config, messages, tools)
        except requests.exceptions.Timeout:
            return _error_result(
                'El LLM tardó demasiado en responder. Intenta de nuevo.',
                tool_calls_log, iteration, start_time, token_usage,
            )
        except requests.exceptions.ConnectionError:
            return _error_result(
                'No se pudo conectar con el servicio de IA. Verifica la conexión.',
                tool_calls_log, iteration, start_time, token_usage,
            )
        except Exception as e:
            return _error_result(str(e), tool_calls_log, iteration, start_time, token_usage)

        # Acumular tokens reportados por el LLM
        usage = llm_response.get('usage', {})
        if usage:
            token_usage['prompt_tokens'] += usage.get('prompt_tokens', 0)
            token_usage['completion_tokens'] += usage.get('completion_tokens', 0)
            token_usage['total_tokens'] += usage.get('total_tokens', 0)

        # Extraer el mensaje del asistente
        choices = llm_response.get('choices', [])
        if not choices:
            return _error_result(
                'El LLM no devolvió una respuesta válida.',
                tool_calls_log, iteration, start_time, token_usage,
            )

        assistant_message = choices[0].get('message', {})
        finish_reason = choices[0].get('finish_reason', '')

        # --- Paso E: Si NO hay tool_calls → respuesta final ---
        raw_tool_calls = assistant_message.get('tool_calls', [])
        # No usar 'finish_reason == stop' como condición de salida cuando hay tool_calls.
        # Gemini a veces devuelve finish_reason='stop' junto con tool_calls pendientes —
        # si cortocircuitamos aquí, el texto previo se devuelve como respuesta final
        # y las tools nunca se ejecutan.
        if not raw_tool_calls:
            reply = assistant_message.get('content', '') or ''

            # Si el LLM devolvió contenido vacío (comportamiento de Gemini en estados
            # indeterminados), inyectar un nudge y continuar el loop en vez de rendirse.
            if not reply.strip() and empty_nudges < 2:
                empty_nudges += 1
                _logger.warning(
                    "LLM devolvió contenido vacío en iter %d (nudge %d/2) — inyectando nudge",
                    iteration, empty_nudges,
                )
                messages.append({'role': 'assistant', 'content': ''})
                messages.append({
                    'role': 'user',
                    'content': '[SISTEMA]: Tu respuesta anterior estaba vacía. '
                               'Por favor responde al usuario con los resultados obtenidos.',
                })
                continue  # siguiente iteración del while

            total_ms = int((time.time() - start_time) * 1000)
            return {
                'success': True,
                'reply': reply,
                'tool_calls_log': tool_calls_log,
                'iterations': iteration,
                'total_time_ms': total_ms,
                'error': None,
                'token_usage': token_usage,
            }

        # --- Paso B: Hay tool_calls → ejecutarlas localmente ---
        # Añadir el mensaje del asistente (con tool_calls) al historial
        messages.append(assistant_message)

        for tc in raw_tool_calls:
            # Defensa: ignorar tool_calls malformados (None o no-dict)
            if not tc or not isinstance(tc, dict):
                _logger.warning("Tool call malformada ignorada: %r", tc)
                continue

            tc_id = tc.get('id', '')
            func = tc.get('function', {}) or {}
            tool_name = func.get('name', '')
            raw_args = func.get('arguments', '{}')

            # Parsear argumentos
            try:
                tool_args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
            except json.JSONDecodeError:
                tool_args = {}

            _logger.info("Ejecutando tool: %s(%s)", tool_name, tool_args)

            # --- Paso C: Ejecutar la tool y capturar resultado/error ---
            result_str = tool_executor.execute_single_tool(env, tool_name, tool_args)

            tool_calls_log.append({
                'tool': tool_name,
                'args': tool_args,
                'result': result_str[:500],    # truncado para auditoría/log
                'result_full': result_str,     # completo para _collect_attachments
            })

            # Añadir resultado como mensaje "tool" al historial
            messages.append({
                'role': 'tool',
                'tool_call_id': tc_id,
                'content': result_str,
            })

        # --- Paso D: Volver al paso A con historial actualizado ---

    # Si llegamos aquí, se agotaron las iteraciones
    return _error_result(
        'El agente alcanzó el límite de iteraciones. Intenta simplificar tu solicitud.',
        tool_calls_log, MAX_ITERATIONS, start_time, token_usage,
    )


# ---------------------------------------------------------------------------
# Pilar 1 — Hilo background con cursor propio (THREAD SAFE)
# ---------------------------------------------------------------------------

def run_agent_background(db, uid, message, history, job_id,
                          context_record=None, attachment=None, is_voice_message=False,
                          audio_attachment_url=None, odoo_context=None):
    """
    Ejecuta el agentic loop en un hilo background con cursor de BD propio.

    THREAD SAFETY:
    - Crea su propio cursor con odoo.registry(db).cursor()
    - El bloque 'with' garantiza cierre del cursor siempre (finally implícito)
    - NUNCA usa el cursor del request HTTP original (ya cerrado)
    - NO usa sudo() — el ORM respeta los permisos del usuario

    Al finalizar, empuja el resultado via bus.bus al canal 'ai_agent/chat_result'.

    Args:
        db: nombre de la base de datos
        uid: ID del usuario (para construir env con sus permisos)
        message: mensaje del usuario ya sanitizado
        history: lista de mensajes previos de la sesión
        job_id: UUID para correlacionar con el frontend
        context_record: dict {'model': str, 'id': int} del registro abierto
        attachment: dict {'name', 'data_b64', 'mime_type'} o None (Pilar 5)
    """
    try:
        with odoo.modules.registry.Registry(db).cursor() as cr:
            env = odoo.api.Environment(cr, uid, odoo_context or {})

            # 1. Construir mensajes (system prompt + history + mensaje + contexto + adjunto)
            try:
                messages = context_builder.build_messages(
                    env, message, history, context_record, attachment=attachment
                )
                # 2. Construir tools schema (respeta permisos del usuario)
                tools = context_builder.build_tools_schema(env)
            except Exception as e:
                _logger.exception("Error construyendo mensajes/tools uid=%s: %s", uid, e)
                messages = [{'role': 'user', 'content': message}]
                tools = []

            # 3. Ejecutar agentic loop
            try:
                loop_result = run_agent_loop(env, messages, tools)
            except Exception as e:
                _logger.exception("Error inesperado en run_agent_loop uid=%s: %s", uid, e)
                loop_result = {
                    'success': False,
                    'reply': '',
                    'tool_calls_log': [],
                    'iterations': 0,
                    'total_time_ms': 0,
                    'error': 'Error interno del agente. Por favor intenta de nuevo.',
                }

            reply = loop_result.get('reply', '')
            tool_calls_log = loop_result.get('tool_calls_log', [])

            # 4. Anti-alucinación: detectar si el LLM afirma haber programado
            #    una tarea sin ejecutar create_scheduled_task
            if _is_hallucinating_scheduled_task(reply, tool_calls_log):
                _logger.warning(
                    "Alucinación detectada: LLM afirma programar tarea sin ejecutarla (uid=%s)",
                    uid,
                )
                try:
                    messages.append({'role': 'assistant', 'content': reply})
                    messages.append({
                        'role': 'user',
                        'content': (
                            '[SISTEMA — AUTO-CORRECCIÓN]: Acabas de afirmar que programaste una '
                            'tarea, pero NO ejecutaste la herramienta create_scheduled_task. '
                            'Debes llamar a create_scheduled_task AHORA para cumplir tu promesa. '
                            'No respondas texto hasta haber ejecutado la herramienta.'
                        ),
                    })
                    correction = run_agent_loop(env, messages, tools)
                    if correction.get('success') and correction.get('reply'):
                        reply = correction['reply']
                        tool_calls_log.extend(correction.get('tool_calls_log', []))
                except Exception as e:
                    _logger.exception("Error en corrección anti-alucinación uid=%s: %s", uid, e)

            # 5. Recolectar adjuntos generados por tools (PDFs, Excels)
            attachments = _collect_attachments(env, tool_calls_log)

            # 5b. Guardar archivo subido por el usuario como ir.attachment
            #     para que el frontend pueda ofrecer link de descarga
            user_attachment = None
            if attachment and attachment.get('data_b64') and attachment.get('name'):
                try:
                    att_rec = env['ir.attachment'].create({
                        'name': attachment['name'],
                        'type': 'binary',
                        'datas': attachment['data_b64'],
                        'mimetype': attachment.get('mime_type', 'application/octet-stream'),
                        'res_model': 'ai.agent.session',
                        'res_id': 0,
                    })
                    user_attachment = {
                        'id': att_rec.id,
                        'name': att_rec.name,
                        'url': f'/web/content/{att_rec.id}?download=true',
                    }
                except Exception as e:
                    _logger.warning("No se pudo guardar el adjunto del usuario: %s", e)

            final_reply = reply or loop_result.get('error') or 'No se recibió respuesta.'

            # 6. Registrar auditoría PRIMERO para obtener log_id
            #    El log_id se incluye en el historial y en la respuesta al frontend
            #    para que el usuario pueda calificar la respuesta.
            log_id = None
            try:
                with odoo.modules.registry.Registry(db).cursor() as cr_log:
                    env_log = odoo.api.Environment(cr_log, uid, {})
                    token_data = loop_result.get('token_usage', {})
                    log_record = env_log['ai.agent.log'].register({
                        'user_id': uid,
                        'input_text': message,
                        'tool_calls_executed': tool_calls_log,
                        'response_time_ms': loop_result.get('total_time_ms', 0),
                        'status': 'ok' if loop_result.get('success') else 'error_openclaw',
                        'error_message': loop_result.get('error'),
                        'prompt_tokens': token_data.get('prompt_tokens', 0),
                        'completion_tokens': token_data.get('completion_tokens', 0),
                        'total_tokens': token_data.get('total_tokens', 0),
                        'loop_iterations': loop_result.get('iterations', 0),
                    })
                    log_id = log_record.id if log_record else None
                    cr_log.commit()
            except Exception as e:
                _logger.error("Error registrando auditoría uid=%s: %s", uid, e)

            # 7. Guardar historial — cursor PROPIO + FOR UPDATE (bloqueo exclusivo)
            #    garantiza commit aunque la transacción principal (cr) esté abortada
            #    y evita race conditions si hay múltiples peticiones simultáneas
            try:
                with odoo.modules.registry.Registry(db).cursor() as cr_hist:
                    env_hist = odoo.api.Environment(cr_hist, uid, {})
                    # get_session_for_writing usa FOR UPDATE (bloqueante, no skip locked)
                    # → espera si otro hilo está escribiendo, nunca crea sesión duplicada
                    session = env_hist['ai.agent.session'].get_session_for_writing(uid)
                    current_history = session.get_message_history()
                    now_iso = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
                    user_entry = {'role': 'user', 'content': message, 'timestamp_utc': now_iso}
                    if is_voice_message:
                        user_entry['isVoiceMessage'] = True
                    if audio_attachment_url:
                        user_entry['audioAttachmentUrl'] = audio_attachment_url
                    if user_attachment:
                        user_entry['userAttachment'] = user_attachment
                    assistant_entry = {'role': 'assistant', 'content': final_reply, 'timestamp_utc': now_iso}
                    if attachments:
                        assistant_entry['attachments'] = attachments
                    if log_id:
                        assistant_entry['log_id'] = log_id
                    new_history = current_history + [user_entry, assistant_entry]
                    max_history = int(env_hist['ir.config_parameter'].sudo().get_param(
                        'ai_agent.max_history_messages', default='40'
                    ))
                    if len(new_history) > max_history:
                        new_history = new_history[-max_history:]
                    session.save_message_history(new_history)
                    cr_hist.commit()
                    _logger.info("Historial guardado uid=%s (%d msgs)", uid, len(new_history))
            except Exception as e:
                _logger.error("Error guardando historial uid=%s: %s", uid, e)

            # 8. Commit del cursor principal (tool_calls, adjuntos creados, etc.)
            try:
                cr.commit()
            except Exception as e:
                _logger.warning(
                    "cr.commit() falló uid=%s job=%s (herramientas no persistidas): %s",
                    uid, job_id, e,
                )

            # Enviar por bus siempre en cursor limpio (independiente del estado de cr)
            try:
                with odoo.modules.registry.Registry(db).cursor() as cr_bus:
                    env_bus = odoo.api.Environment(cr_bus, uid, {})
                    env_bus['bus.bus']._sendone(
                        env_bus.user.partner_id,
                        'ai_agent/chat_result',
                        {
                            'job_id': job_id,
                            'reply': final_reply,
                            'attachments': attachments,
                            'user_attachment': user_attachment,
                            'log_id': log_id,
                        },
                    )
                    cr_bus.commit()
            except Exception as e:
                _logger.exception(
                    "Error enviando resultado por bus uid=%s job=%s: %s", uid, job_id, e,
                )

    except Exception:
        _logger.exception(
            "Error crítico en run_agent_background uid=%s job=%s", uid, job_id
        )
        # Notificar error genérico al usuario (sin exponer detalles internos)
        try:
            with odoo.modules.registry.Registry(db).cursor() as cr_err:
                env_err = odoo.api.Environment(cr_err, uid, {})
                env_err['bus.bus']._sendone(
                    env_err.user.partner_id,
                    'ai_agent/chat_result',
                    {
                        'job_id': job_id,
                        'reply': (
                            'Ocurrió un error procesando tu solicitud. '
                            'Por favor intenta de nuevo.'
                        ),
                        'attachments': [],
                    },
                )
                cr_err.commit()
        except Exception:
            _logger.exception("Error notificando error al usuario uid=%s", uid)
    # El 'with' cierra el cursor automáticamente — nunca hay conexiones zombie


# ---------------------------------------------------------------------------
# Pilar 5 — Transcripción de audio (Speech-to-Text)
# ---------------------------------------------------------------------------

def transcribe_audio(env, audio_base64: str) -> str:
    """
    Transcribe audio usando la API más adecuada según la configuración:

    - Si hay stt_api_key + stt_base_url configurados → Whisper-compatible
    - Si base_url es Gemini → API nativa generateContent (más confiable)
    - Otro proveedor OpenAI-compatible → endpoint /audio/transcriptions

    El audio llega como data URL "data:audio/webm;base64,..." o base64 puro.
    """
    params = env['ir.config_parameter'].sudo()

    # Extraer MIME type y base64 puro del data URL
    mime_type = 'audio/webm'
    clean_base64 = audio_base64
    if ',' in audio_base64:
        header, clean_base64 = audio_base64.split(',', 1)
        # header = "data:audio/webm;base64" → extraer mime
        if ':' in header and ';' in header:
            mime_type = header.split(':')[1].split(';')[0]

    if not clean_base64 or len(clean_base64) < 100:
        raise Exception("Audio vacío o demasiado corto para transcribir.")

    try:
        audio_bytes = base64.b64decode(clean_base64)
    except Exception as e:
        raise Exception(f"Error decodificando audio: {e}") from e

    if len(audio_bytes) < 500:
        raise Exception(
            "Audio demasiado corto (menos de 500 bytes). "
            "Graba al menos 1-2 segundos hablando."
        )

    _logger.info("STT: mime=%s bytes=%d", mime_type, len(audio_bytes))

    # Prioridad 1: STT explícito configurado (Whisper u otro proveedor)
    stt_api_key = params.get_param('ai_agent.stt_api_key', default='')
    stt_base_url = params.get_param('ai_agent.stt_base_url', default='').rstrip('/')
    if stt_api_key and stt_base_url:
        return _transcribe_whisper_compatible(
            api_key=stt_api_key,
            base_url=stt_base_url,
            model='whisper-1',
            audio_bytes=audio_bytes,
            mime_type=mime_type,
        )

    # Prioridad 2: usar el mismo LLM ya configurado
    api_key = params.get_param('ai_agent.llm_api_key', default='')
    base_url = params.get_param(
        'ai_agent.llm_base_url',
        default='https://generativelanguage.googleapis.com/v1beta/openai',
    ).rstrip('/')
    model = params.get_param('ai_agent.llm_model', default='gemini-2.0-flash')

    if not api_key:
        raise Exception(
            "No hay API key configurada. Ve a Ajustes → Parámetros del sistema "
            "y configura 'ai_agent.llm_api_key'."
        )

    # Detectar si es Gemini → usar API nativa (más confiable para audio)
    if 'generativelanguage.googleapis.com' in base_url:
        return _transcribe_gemini_native(
            api_key=api_key,
            model=model,
            audio_base64=clean_base64,
            mime_type=mime_type,
        )

    # Cualquier otro proveedor OpenAI-compatible
    return _transcribe_whisper_compatible(
        api_key=api_key,
        base_url=base_url,
        model=model,
        audio_bytes=audio_bytes,
        mime_type=mime_type,
    )


def _transcribe_gemini_native(api_key: str, model: str,
                               audio_base64: str, mime_type: str) -> str:
    """
    Transcribe audio usando la API nativa de Gemini (generateContent).
    Soporta: audio/webm, audio/ogg, audio/mp4, audio/mpeg, audio/wav.
    No usa la capa OpenAI-compatible — es más confiable para audio.
    """
    # Usar gemini-2.0-flash si el modelo configurado no existe o no soporta audio
    safe_model = model if model else 'gemini-2.0-flash'

    url = (
        f"https://generativelanguage.googleapis.com/v1beta/models/"
        f"{safe_model}:generateContent?key={api_key}"
    )
    body = {
        "contents": [{
            "parts": [
                {
                    "inlineData": {
                        "mimeType": mime_type,
                        "data": audio_base64,
                    }
                },
                {
                    "text": (
                        "Transcribe exactly what is said in this audio. "
                        "Return ONLY the transcribed text. "
                        "If the audio is in Spanish, return the Spanish text. "
                        "Do not add any commentary, explanation, or formatting."
                    )
                },
            ]
        }],
        "generationConfig": {
            "temperature": 0,
            "maxOutputTokens": 1024,
        },
    }

    _logger.info("Gemini STT native → modelo=%s mime=%s", safe_model, mime_type)

    try:
        response = requests.post(url, json=body, timeout=45)
    except requests.exceptions.Timeout:
        raise Exception("Gemini tardó demasiado en transcribir. Intenta de nuevo.")
    except requests.exceptions.ConnectionError:
        raise Exception("No se pudo conectar con Gemini. Verifica la conexión.")

    if response.status_code != 200:
        error_detail = ''
        try:
            error_detail = response.json().get('error', {}).get('message', response.text[:300])
        except Exception:
            error_detail = response.text[:300]
        raise Exception(f"Gemini STT error (HTTP {response.status_code}): {error_detail}")

    data = response.json()
    try:
        text = (
            data['candidates'][0]['content']['parts'][0]['text']
        ).strip()
    except (KeyError, IndexError, TypeError):
        # Verificar si fue bloqueado por safety filters
        finish_reason = (
            data.get('candidates', [{}])[0].get('finishReason', '')
        )
        if finish_reason == 'SAFETY':
            raise Exception("El audio fue bloqueado por filtros de seguridad.")
        if finish_reason == 'STOP':
            raise Exception(
                "No se detectó voz en el audio. "
                "Habla más cerca del micrófono o intenta grabar de nuevo."
            )
        raise Exception(f"Respuesta inesperada de Gemini STT: {str(data)[:200]}")

    if not text:
        raise Exception(
            "No se obtuvo texto del audio. "
            "El audio puede estar en silencio o ser ininteligible."
        )

    _logger.info("STT exitosa (Gemini native): %d caracteres", len(text))
    return text


def _transcribe_whisper_compatible(api_key: str, base_url: str, model: str,
                                    audio_bytes: bytes, mime_type: str) -> str:
    """
    Transcribe audio usando un endpoint Whisper-compatible (OpenAI, local, etc.).
    Formato multipart/form-data con 'file' y 'model'.
    """
    # Mapear MIME type a extensión de archivo
    ext_map = {
        'audio/webm': 'audio.webm',
        'audio/ogg': 'audio.ogg',
        'audio/mp4': 'audio.mp4',
        'audio/mpeg': 'audio.mp3',
        'audio/mp3': 'audio.mp3',
        'audio/wav': 'audio.wav',
        'audio/x-wav': 'audio.wav',
    }
    filename = ext_map.get(mime_type, 'audio.webm')

    url = f"{base_url}/audio/transcriptions"
    headers = {'Authorization': f"Bearer {api_key}"}
    files = {
        'file': (filename, audio_bytes, mime_type),
        'model': (None, model),
    }

    _logger.info("Whisper STT → %s modelo=%s bytes=%d", url, model, len(audio_bytes))

    try:
        response = requests.post(url, headers=headers, files=files, timeout=30)
    except requests.exceptions.Timeout:
        raise Exception("El servicio STT tardó demasiado. Intenta de nuevo.")
    except requests.exceptions.ConnectionError:
        raise Exception("No se pudo conectar con el servicio STT.")

    if response.status_code != 200:
        raise Exception(
            f"STT error (HTTP {response.status_code}): {response.text[:400]}"
        )

    text = response.json().get('text', '').strip()
    if not text:
        raise Exception("El STT no devolvió texto. El audio puede estar en silencio.")

    _logger.info("STT exitosa (Whisper): %d caracteres", len(text))
    return text


# ---------------------------------------------------------------------------
# Helpers privados
# ---------------------------------------------------------------------------

def _is_hallucinating_scheduled_task(reply: str, tool_calls_log: list) -> bool:
    """
    Detecta si el LLM afirma haber programado una tarea sin ejecutar
    create_scheduled_task (alucinación de acción).
    """
    if not reply:
        return False

    reply_lower = reply.lower()
    hallucination_markers = [
        'he programado', 'he agendado', 'quedó programada',
        'tarea programada', 'se ejecutará', 'la programé',
        'scheduled the task', 'task has been scheduled',
    ]
    claims_scheduled = any(m in reply_lower for m in hallucination_markers)
    if not claims_scheduled:
        return False

    # Verificar que realmente se ejecutó create_scheduled_task
    executed_tools = {tc.get('tool') for tc in tool_calls_log}
    actually_scheduled = 'create_scheduled_task' in executed_tools
    return not actually_scheduled


def _collect_attachments(env, tool_calls_log: list) -> list:
    """
    Recolecta los ir.attachment generados por tools (PDF, Excel) en este ciclo.
    Retorna lista de {id, name, url} para enviar al frontend.
    """
    attachments = []
    for tc in tool_calls_log:
        try:
            result_raw = tc.get('result_full') or tc.get('result', '')
            if not result_raw:
                continue
            result = json.loads(result_raw) if isinstance(result_raw, str) else result_raw
            att_id = result.get('attachment_id')
            att_name = result.get('attachment_name', '')
            if att_id and att_name:
                att = env['ir.attachment'].browse(int(att_id))
                if att.exists():
                    attachments.append({
                        'id': att.id,
                        'name': att.name,
                        'url': f'/web/content/{att.id}?download=true',
                    })
        except Exception as att_err:
            _logger.warning("Error procesando adjunto de tool_call: %s", att_err)
    return attachments


def _error_result(error_msg: str, tool_calls_log: list,
                  iterations: int, start_time: float, token_usage: dict = None) -> dict:
    """Genera un resultado de error estándar."""
    return {
        'success': False,
        'reply': '',
        'tool_calls_log': tool_calls_log,
        'iterations': iterations,
        'total_time_ms': int((time.time() - start_time) * 1000),
        'error': error_msg,
        'token_usage': token_usage or {'prompt_tokens': 0, 'completion_tokens': 0, 'total_tokens': 0},
    }
