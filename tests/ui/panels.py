"""CSS selector for each of the twelve dashboard panel roots, as they exist in the legacy index.html.

Each selector must match exactly one element. Elements outside every panel are 'shell': the sidebar tab buttons
(#sidebarTabs), #wikiBackdrop and #toast, plus the layout wrappers (main.shell, #layoutGrid, .controls, #runsSidebar).
"""
from __future__ import annotations

PANELS: dict[str, str] = {
    "header": "header.app-header",
    "alerts": "#alertStrip",
    "stream": "section[aria-label='Emulator Stream']",
    "master": "section[aria-label='Automation Controls']",
    "routines": "section[aria-label='Routines']",
    "profiles": "section[aria-label='Profiles']",
    "flow": "section[aria-label='Run Flow and Guards']",
    "history": "#tabRuns",
    "loadout": "#tabLoadout",
    "telemetry": "#tabTelemetry",
    "wiki": "#wikiDrawer",
    "profile_drawer": "#profileDrawer",
}
