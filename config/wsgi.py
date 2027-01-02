"""
WSGI config for config project.

It exposes the WSGI callable as a module-level variable named ``application``.

For more information on this file, see
https://docs.djangoproject.com/en/6.0/howto/deployment/wsgi/
"""

import logging
import os

from django.core.wsgi import get_wsgi_application

from config.logging_filters import FeedTokenFilter

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

application = get_wsgi_application()

# gunicorn 自身のログ（エラーと、有効にした場合のアクセスログ）にも、購読URLのトークンを残さない
for _name in ("gunicorn.error", "gunicorn.access"):
    logging.getLogger(_name).addFilter(FeedTokenFilter())
