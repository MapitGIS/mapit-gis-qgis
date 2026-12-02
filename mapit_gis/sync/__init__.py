"""The sync engine and its adapter.

client.py and sync_extension.py are copied byte for byte from
mapit-geopackage-schema at the commit PIN names (scripts/update-engine.sh) and
never edited here: CI compares them with that commit (docs/phase-2.md, D8, D42).
They are licensed GPL-3.0-or-later, as the rest of the plugin (D39). adapter.py
is the plugin's own: the engine's transport over net.py, its cancellable sleep,
and what a result means in words.
"""
