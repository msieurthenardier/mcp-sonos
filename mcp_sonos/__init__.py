"""Sonos MCP server — local control over WiFi via UPnP/SoCo."""

__version__ = "1.4.1"

from .controller import SonosController

__all__ = ["SonosController", "__version__"]
