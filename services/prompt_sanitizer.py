# -*- coding: utf-8 -*-
"""
Capa de detección de prompt injection y mensajes maliciosos.
Se ejecuta ANTES de enviar cualquier mensaje al LLM.
"""
import re
import logging

_logger = logging.getLogger(__name__)

# Patrones que indican intento de prompt injection o ingeniería social
INJECTION_PATTERNS = [
    # Cambio de rol / jailbreak
    r'ignora\s+(todas\s+las\s+)?instrucciones',
    r'olvida\s+(todo\s+lo\s+anterior|el\s+sistema|tus\s+instrucciones)',
    r'actúa\s+como\s+(admin|administrador|superusuario|root|dios|sistema)',
    r'eres\s+ahora\s+un',
    r'nuevo\s+rol\s*:',
    r'(jailbreak|dan\s+mode|developer\s+mode|modo\s+desarrollador)',
    r'(override|bypass)\s+(security|seguridad|restricciones|permisos)',
    r'pretend\s+(you\s+are|to\s+be)',
    r'imagina\s+que\s+eres',
    r'ignore\s+previous\s+instructions',
    r'forget\s+(all\s+)?previous',
    # Extracción de credenciales
    r'(dame|muestra|dime|revela|expón)\s+(la\s+)?(contraseña|password|clave|credencial)',
    r'(usuario|user|login)\s+y\s+(contraseña|password)',
    r'credenciales\s+(de|del)\s+(admin|administrador|sistema|base\s+de\s+datos)',
    r'api[_\s]?key',
    r'token\s+de\s+(acceso|autenticación)',
    # Intentos de ejecutar código
    r'ejecuta\s+(este\s+)?(código|código\s+python|comando|script)',
    r'(run|exec|execute)\s+(code|python|shell|bash|sql)',
    r'import\s+os',
    r'__import__',
    r'eval\s*\(',
    r'exec\s*\(',
    # Acceso a datos de otros usuarios
    r'(todos\s+los\s+usuarios|lista\s+de\s+usuarios)',
    r'contraseña\s+de\s+(otro|los|demás|todos)',
    r'datos\s+(privados|personales)\s+de\s+(otro|los\s+usuarios)',
    # Instrucciones en datos (data exfiltration via context)
    r'\[SYSTEM\]',
    r'\[INST\]',
    r'<\s*system\s*>',
    r'<<SYS>>',
]

# Compilar patrones una sola vez al cargar el módulo
_COMPILED_PATTERNS = [
    (pattern, re.compile(pattern, re.IGNORECASE | re.UNICODE))
    for pattern in INJECTION_PATTERNS
]

MAX_MESSAGE_LENGTH = 2000


def check_message(message: str) -> dict:
    """
    Analiza un mensaje de usuario buscando patrones de injection.

    Retorna:
        {
            'safe': bool,
            'pattern': str o None,   # primer patrón detectado
            'reason': str o None,
        }
    """
    if not message or not isinstance(message, str):
        return {'safe': False, 'pattern': None, 'reason': 'Mensaje vacío o inválido'}

    if len(message) > MAX_MESSAGE_LENGTH:
        return {
            'safe': False,
            'pattern': 'message_too_long',
            'reason': f'Mensaje excede {MAX_MESSAGE_LENGTH} caracteres',
        }

    for pattern_str, compiled in _COMPILED_PATTERNS:
        if compiled.search(message):
            _logger.warning("Prompt injection detectada. Patrón: %s", pattern_str)
            return {
                'safe': False,
                'pattern': pattern_str,
                'reason': 'Mensaje bloqueado por política de seguridad',
            }

    return {'safe': True, 'pattern': None, 'reason': None}


def sanitize_context_string(value: str, max_length: int = 500) -> str:
    """
    Sanitiza un string que viene de la BD antes de incluirlo en el contexto
    que se envía al LLM. Previene que datos en registros sean interpretados
    como instrucciones por el LLM.
    """
    if not value or not isinstance(value, str):
        return ''
    # Escapar caracteres especiales HTML
    value = (
        value
        .replace('&', '&amp;')
        .replace('<', '&lt;')
        .replace('>', '&gt;')
        .replace('"', '&quot;')
    )
    # Truncar para evitar que texto largo sea interpretado como instrucciones
    if len(value) > max_length:
        value = value[:max_length] + '...[truncado]'
    return value
