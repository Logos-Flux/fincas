"""ASGI config for Fincas.

Exposes the ASGI callable as a module-level variable named ``application``.
"""

import os

from django.core.asgi import get_asgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.prod")

application = get_asgi_application()

# A plugin may serve a path prefix with its own ASGI application
# (docs/plugins.md, "ASGI mounts"). With none installed this returns the
# object above unchanged.
from core.plugins.asgi import with_plugin_mounts  # noqa: E402

application = with_plugin_mounts(application)
