"""app-config: where the plugin signs in and syncs, and the key it sends.

The portal answers { sync_url, supabase_url, supabase_publishable_key }
(cloud-platform src/lib/app-config.ts). The plugin learns the sign-in address
and key only from here (O2, D32). Each address passes net.py's checks (D22,
D29); a refused or missing sync address keeps the built-in one, and without a
usable sign-in address and key, sign-in waits. The last good answer is kept per
host set, so a failed read at start does not block a signed-in person.
"""

import json
from dataclasses import dataclass

from .. import net


@dataclass(frozen=True)
class AppConfig:
    sync_origin: str
    gotrue_origin: str | None
    publishable_key: str | None

    @property
    def can_sign_in(self):
        return bool(self.gotrue_origin and self.publishable_key)


def parse(body, host_set):
    """The usable parts of an app-config answer, or None if it is not one."""
    try:
        answer = json.loads(body)
    except (TypeError, ValueError):
        return None
    if not isinstance(answer, dict):
        return None
    key = answer.get("supabase_publishable_key")
    key = key.strip() if isinstance(key, str) and key.strip() else None
    if host_set.local:
        # The local stack's addresses are fixed; only the key comes from the answer.
        return AppConfig(host_set.sync, host_set.gotrue, key)
    gotrue = net.accept_gotrue_origin(answer.get("supabase_url"))
    return AppConfig(
        net.accept_sync_origin(answer.get("sync_url")),
        gotrue,
        key if gotrue else None,
    )


def fallback(host_set):
    """What the plugin knows before any answer: where to sync, not where to sign in."""
    if host_set.local:
        return AppConfig(host_set.sync, host_set.gotrue, None)
    return AppConfig(net.SYNC_ORIGIN, None, None)


class ConfigHolder:
    """The current app-config for one host set, with the last good one kept."""

    _KEY = "app_config"

    def __init__(self, host_set, settings):
        self.host_set = host_set
        self._settings = settings.scoped(host_set.name)
        stored = self._settings.value(self._KEY)
        kept = parse(stored, host_set) if stored else None
        self.current = kept or fallback(host_set)
        # Whether Mapit GIS Cloud has answered app-config at all, now or before: with an
        # answer that offers no sign-in, the dock says so rather than blaming the network.
        self.heard = kept is not None

    def fetch(self, runner, transport, done):
        """Ask the portal; keep a usable answer; done(config) on the main thread."""
        prepared = net.prepare("app_config", host_set=self.host_set)

        def finished(result, error):
            if error is None and isinstance(result, net.Result) and 200 <= result.status < 300:
                parsed = parse(result.body, self.host_set)
                if parsed is not None:
                    self.current = parsed
                    self.heard = True
                    self._settings.set_value(self._KEY, result.body.decode("utf-8", "replace"))
            done(self.current)

        runner.run("Mapit GIS Cloud: app-config", lambda: transport.send(prepared), finished)
