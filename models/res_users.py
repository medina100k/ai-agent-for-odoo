# -*- coding: utf-8 -*-
from odoo import fields, models


class ResUsers(models.Model):
    _inherit = 'res.users'

    # Desactiva el onboarding automático de OdooBot para todos los usuarios nuevos.
    # El chat de OdooBot se abre solo cuando odoobot_state = 'not_initialized'.
    odoobot_state = fields.Selection(default='disabled')
