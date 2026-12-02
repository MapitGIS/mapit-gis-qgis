"""Talking to Mapit GIS Cloud: app-config, the session, this install's place, the lists.

Every module here reaches a server only through mapit_gis/net.py. The services a
flow needs (the transport, the credential store, the settings, the task runner)
are passed in, so each flow can be tested without a network or QGIS.
"""
