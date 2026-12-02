"""Where the plugin keeps what is not secret, in QGIS's own settings.

Keys live under mapit_gis/, and everything about a session under the host set
it was made with (mapit_gis/<host set>/...), so a development checkout switched
between the local stack and production never mixes the two (phase 1 review,
outside voice C1). Account data sits under the user as well
(mapit_gis/<host set>/<user id>/...), so one person's lists are never shown to
another (D37).
"""

ROOT = "mapit_gis"


class Settings:
    """A small view of a key-value backend, scoped by a prefix.

    The backend is QgsSettings in QGIS, or a plain dict in tests. Only strings are
    stored; callers encode anything else themselves.
    """

    def __init__(self, backend=None, prefix=ROOT):
        if backend is None:
            from qgis.core import QgsSettings

            backend = _QgsSettingsBackend(QgsSettings())
        elif isinstance(backend, dict):
            backend = _DictBackend(backend)
        self._backend = backend
        self._prefix = prefix

    def scoped(self, *parts):
        clean = [str(part).replace("/", "_") for part in parts if part]
        return Settings(self._backend, "/".join([self._prefix, *clean]))

    def _key(self, name):
        return f"{self._prefix}/{name}"

    def value(self, name, default=None):
        found = self._backend.get(self._key(name))
        return default if found is None else found

    def set_value(self, name, value):
        self._backend.set(self._key(name), value)

    def remove(self, name):
        self._backend.remove(self._key(name))

    def clear(self):
        """Remove every key under this scope."""
        self._backend.remove_prefix(self._prefix + "/")


class _QgsSettingsBackend:
    def __init__(self, settings):
        self._s = settings

    def get(self, key):
        value = self._s.value(key, None)
        return None if value is None else str(value)

    def set(self, key, value):
        self._s.setValue(key, value)

    def remove(self, key):
        self._s.remove(key)

    def remove_prefix(self, prefix):
        self._s.remove(prefix.rstrip("/"))


class _DictBackend:
    def __init__(self, data):
        self.data = data

    def get(self, key):
        return self.data.get(key)

    def set(self, key, value):
        self.data[key] = value

    def remove(self, key):
        self.data.pop(key, None)

    def remove_prefix(self, prefix):
        for key in [k for k in self.data if k.startswith(prefix)]:
            del self.data[key]
