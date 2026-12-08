"""Device handover sheet for published Pretalx agendas.

This app adds a numbered interpretation-device handover manifest that stays in
sync with every published schedule version.  It implements the two-party
give/receive confirmations, same-room in-place continuation, warehouse return,
location-scoped handler permissions, conflict marking and the version-reconcile
rules described in the project brief.
"""

__version__ = "1.0.0"
