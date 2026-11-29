"""Lightweight, proxy-authenticated FastAPI management application."""

from checkin_app.web.app import create_app
from checkin_app.web.settings import WebSettings

__all__ = ["WebSettings", "create_app"]
