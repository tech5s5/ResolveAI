"""Compatibility shim forwarding legacy `supportmind` imports to `resolveai`."""

from resolveai import __app_name__, __version__

__all__ = ["__app_name__", "__version__"]
