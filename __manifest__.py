# -*- coding: utf-8 -*-
{
    'name': 'AI Agent Bridge',
    'version': '1.0',
    'summary': 'Agente IA nativo con Agentic Loop conectado a Gemini/OpenAI',
    'description': (
        'Agente IA autónomo conectado a APIs de LLM (Gemini, OpenAI, Anthropic) '
        'usando Function Calling con Agentic Loop, UX Asíncrona, Sandbox Dinámico '
        'y soporte Multimodal (Visión). Arquitectura Híbrida Enterprise.'
    ),
    'author': 'Juan Medina',
    'category': 'Extra Tools',
    'sequence': 99,
    'depends': [
        'base',
        'web',
        'mail',
        'bus',
        'crm',
        'sale',
        'sale_crm',
        'sale_management',
        'account',
        'stock',
        'calendar',
    ],
    'data': [
        'security/ai_agent_groups.xml',
        'security/ir.model.access.csv',
        'views/ai_agent_log_views.xml',
        'views/ai_agent_scheduled_task_views.xml',
        'views/ai_agent_menu.xml',
        'data/ir_cron_scheduled_tasks.xml',
    ],
    'assets': {
        'web.assets_backend': [
            'ai_agent_bridge/static/src/components/AiChatPanel.scss',
            'ai_agent_bridge/static/src/components/AiChatPanel.xml',
            'ai_agent_bridge/static/src/components/AiChatPanel.js',
        ],
    },
    'installable': True,
    'application': True,
    'auto_install': False,
    'license': 'LGPL-3',
}
