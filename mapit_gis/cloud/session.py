"""The Mapit GIS Cloud session: sign in, stay signed in, sign out (plan 7.2, D17, D34).

State lives on QGIS's main thread; every request runs in a task through the
runner and comes back here. The path of a sign-in:

    code requested --> verify --> STORE the renewal --> app-config --> register
                         |            |                                   |
                       4xx: "not     refused (a cancelled             409: the portal's
                       valid"        master password): end the         words; end the new
                                     new session, forget it            session, forget it

    any 4xx at a  --> the renewal is taken, under the profile lock, from the
    call: 401          credential store (the only copy, D34), exchanged once,
                       and the new one stored before use; the call runs again
                       once; a second 401, or a refused renewal: expired

    sign out --> renew first if expired --> free the place --> end the session
                 --> forget, whatever happened, and name any step that failed

"End the session" is GoTrue's logout?scope=local, which ends this session only
(spike S7); nothing here ever ends the person's other sessions.
"""

import base64
import json
import math
import os
import time
import traceback
from dataclasses import dataclass

from .. import net
from . import devices

SENT = "sent"
WAIT = "wait"
UNREACHABLE = "unreachable"
NOT_VALID = "not_valid"
SIGNED_IN = "signed_in"
REFUSED = "refused"
STORE_REFUSED = "store_refused"
FAILED = "failed"
EXPIRED = "expired"
OK = "ok"
SIGNED_OUT = "signed_out"

# Steps sign-out names when they could not be done.
PLACE_NOT_FREED = "place"
SESSION_NOT_ENDED = "session"

RATE_LIMITED = "rate_limited"  # GoTrue's 429, beside the plugin's own wait between presses
NOT_OFFERED = "not_offered"  # app-config answered, without a sign-in address and key

CODE_WAIT_SECONDS = 60  # the wait between two code requests
LOCK_RETRY_MS = 250
LOCK_ATTEMPTS = 240  # a minute: longer than any one renewal, which QGIS's timeout bounds

_RENEWAL = "session/renewal"


@dataclass(frozen=True)
class Outcome:
    kind: str
    message: str | None = None
    seconds: int = 0
    failures: tuple = ()
    result: object = None


def _json(value):
    return json.dumps(value).encode("utf-8")


def _answer(result):
    try:
        data = json.loads(result.body)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def token_expiry(access):
    """The `exp` of a JWT access token, read without checking it, or None."""
    try:
        payload = access.split(".")[1]
        data = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return float(data["exp"])
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        return None


class Session:
    def __init__(self, host_set, config, settings, store, lock, runner, transport, qgis_version, clock=time.time):
        self.host_set = host_set
        self.config = config
        self._settings = settings
        self.settings = settings  # the plugin's own, for choices like the download folder
        self._host = settings.scoped(host_set.name)
        self._store = store
        self._lock = lock
        self._runner = runner
        self._transport = transport
        self._qgis_version = qgis_version
        self._clock = clock
        self._access = None
        self._next_code_at = 0.0
        self._refreshing = False
        self._refresh_waiters = []
        self._access_listeners = []
        self.install_id = devices.install_id(settings)

    # --- who is told when the access token changes (phase 2b, D53) ---------------

    def on_access(self, listener):
        """listener(access or None) on the main thread: a new token after a sign-in or a
        renewal, or None when the session is forgotten for any reason."""
        self._access_listeners.append(listener)

    def _tell(self, access):
        for listener in list(self._access_listeners):
            try:
                listener(access)
            except Exception:  # noqa: BLE001 (a listener's failure must never stop a renewal or a sign-out)
                traceback.print_exc()

    # --- what the dock reads ----------------------------------------------------

    @property
    def email(self):
        return self._host.value("email")

    @property
    def user_id(self):
        return self._host.value("user_id")

    @property
    def signed_in(self):
        return bool(self.user_id)

    def user_settings(self):
        """Settings for this account (D37): its lists and its working organisation."""
        user = self.user_id
        return self._host.scoped(user) if user else None

    def seconds_until_next_code(self):
        return max(0, math.ceil(self._next_code_at - self._clock()))

    # --- signing in -------------------------------------------------------------------

    def request_code(self, email, done):
        """One request per press, never retried (D7); the same answer either way (D18)."""
        email = (email or "").strip().lower()
        wait = self.seconds_until_next_code()
        if wait:
            done(Outcome(WAIT, seconds=wait))
            return
        cfg = self.config.current
        if not cfg.can_sign_in:
            done(self._no_sign_in())
            return
        try:
            prepared = net.prepare(
                "otp", host_set=self.host_set, gotrue_origin=cfg.gotrue_origin, apikey=cfg.publishable_key,
                body=_json({"email": email, "create_user": False}),
            )
        except net.Refused:
            done(Outcome(UNREACHABLE))
            return
        # The wait starts with the press, whatever the answer (D7).
        self._next_code_at = self._clock() + CODE_WAIT_SECONDS

        def finished(result, error):
            if error is not None or result is None:
                done(Outcome(FAILED, message=getattr(error, "kind", None)))
            elif result.status == 429:
                done(Outcome(WAIT, message=RATE_LIMITED, seconds=CODE_WAIT_SECONDS))
            elif result.status >= 500:
                done(Outcome(FAILED))
            else:
                # Any other answer: the same words, whether or not there is an account (D18).
                done(Outcome(SENT))

        self._runner.run("Mapit GIS Cloud: sign-in code", lambda: self._transport.send(prepared), finished)

    def verify(self, email, code, done):
        email = (email or "").strip().lower()
        cfg = self.config.current
        if not cfg.can_sign_in:
            done(self._no_sign_in())
            return
        try:
            prepared = net.prepare(
                "verify", host_set=self.host_set, gotrue_origin=cfg.gotrue_origin, apikey=cfg.publishable_key,
                body=_json({"type": "email", "email": email, "token": (code or "").strip()}),
            )
        except net.Refused:
            done(Outcome(UNREACHABLE))
            return

        def finished(result, error):
            if error is not None or result is None or result.status >= 500:
                done(Outcome(FAILED, message=getattr(error, "kind", None)))
                return
            if not 200 <= result.status < 300:
                done(Outcome(NOT_VALID))
                return
            data = _answer(result)
            access = data.get("access_token")
            renewal = data.get("refresh_token")
            user = data.get("user") if isinstance(data.get("user"), dict) else {}
            if not (isinstance(access, str) and isinstance(renewal, str) and user.get("id")):
                done(Outcome(FAILED))
                return
            # Store first: a cancelled master password stops the sign-in before a
            # device place is taken (plan 7.2 step 3, D17).
            if not self._store.set(self._renewal_key(), renewal):
                self._end_new_session(access, lambda: done(Outcome(STORE_REFUSED)))
                return
            self._host.set_value("email", str(user.get("email") or email))
            self._host.set_value("user_id", str(user["id"]))
            self._access = access
            self._tell(access)
            self.config.fetch(self._runner, self._transport, lambda _cfg: self._register_at_sign_in(access, done))

        self._runner.run("Mapit GIS Cloud: sign in", lambda: self._transport.send(prepared), finished)

    def _no_sign_in(self):
        """Sign-in waits for app-config's address and key (O2): say which is missing."""
        return Outcome(UNREACHABLE, message=NOT_OFFERED if self.config.heard else None)

    def _register_at_sign_in(self, access, done):
        try:
            prepared = self._register_request(access)
        except net.Refused:
            done(Outcome(SIGNED_IN))
            return

        def finished(result, error):
            found = devices.refusal(result) if error is None else None
            if found and found[1]:
                # About a licence: the portal's words, and the sign-in stands (client contract).
                done(Outcome(SIGNED_IN, message=found[0]))
            elif found:
                self._end_new_session(access, lambda: done(Outcome(REFUSED, message=found[0])))
            else:
                # Only a 409 refuses; any other failure keeps the sign-in (MapitCloud.kt:950-951).
                done(Outcome(SIGNED_IN))

        self._runner.run("Mapit GIS Cloud: register this computer", lambda: self._transport.send(prepared), finished)

    def _register_request(self, access):
        return net.prepare(
            "device_register", host_set=self.host_set, bearer=access,
            body=devices.register_body(self.install_id, self._qgis_version),
        )

    def register(self, done):
        """Register again (before a download); done(Outcome) with REFUSED on a 409."""

        def finished(outcome):
            if outcome.kind != OK:
                done(outcome)
                return
            message = devices.refusal_message(outcome.result)
            done(Outcome(REFUSED, message=message) if message else outcome)

        self.call(self._register_request, finished, "Mapit GIS Cloud: register this computer")

    def _end_new_session(self, access, then):
        """End a session just made, on the server first, then forget it here (D17)."""
        cfg = self.config.current
        try:
            prepared = net.prepare(
                "logout", host_set=self.host_set, gotrue_origin=cfg.gotrue_origin,
                apikey=cfg.publishable_key, bearer=access,
            )
        except net.Refused:
            self._forget()
            then()
            return

        def finished(_result, _error):
            self._forget()
            then()

        self._runner.run("Mapit GIS Cloud: end the session", lambda: self._transport.send(prepared), finished)

    # --- calls that carry the session ----------------------------------------------------

    def call(self, build, done, description="Mapit GIS Cloud"):
        """Run build(access) -> net.Prepared in a task; renew once on a 401 and run it again.

        done(Outcome) on the main thread: OK with the Result (any status the server
        gave), EXPIRED, UNREACHABLE, or FAILED with the error kind as its message.
        """
        self._call(build, done, description, retried=False)

    def _call(self, build, done, description, retried):
        if self._access is None:
            if retried:
                done(Outcome(EXPIRED))
                return
            self.refresh(lambda o: self._call(build, done, description, True) if o.kind == OK else done(o))
            return
        used = self._access
        try:
            prepared = build(used)
        except net.Refused as refused:
            done(Outcome(FAILED, message=refused.kind))
            return

        def finished(result, error):
            if error is not None:
                done(Outcome(FAILED, message=getattr(error, "kind", net.OFFLINE)))
            elif result.status == 401 and not retried:
                if self._access is not None and self._access != used:
                    # Another call renewed the session while this one was out.
                    self._call(build, done, description, True)
                    return
                self._access = None
                self.refresh(lambda o: self._call(build, done, description, True) if o.kind == OK else done(o))
            elif result.status == 401:
                self._forget()
                done(Outcome(EXPIRED))
            else:
                done(Outcome(OK, result=result))

        self._runner.run(description, lambda: self._transport.send(prepared), finished)

    def with_access(self, done, margin=30):
        """done(outcome, access) with an access token good for margin seconds more, renewed first
        when needed.

        For work that cannot go through call(), such as a download streamed with net.start, or a
        token handed to QGIS's own providers (phase 2b), which asks for a wider margin.
        """
        if not self.access_expired(margin):
            done(Outcome(OK), self._access)
            return
        self.refresh(lambda o: done(o, self._access if o.kind == OK else None))

    def access_expired(self, margin=30):
        expiry = token_expiry(self._access) if self._access else None
        return self._access is None or expiry is None or expiry <= self._clock() + margin

    # --- renewing (D17, D34) ----------------------------------------------------------------

    def refresh(self, done):
        """Renew the session, one renewal at a time in this QGIS and across windows."""
        self._refresh_waiters.append(done)
        if self._refreshing:
            return
        self._refreshing = True
        self._acquire(0)

    def _acquire(self, attempt):
        if self._lock.try_lock():
            self._refresh_locked()
        elif attempt >= LOCK_ATTEMPTS:
            self._finish_refresh(Outcome(FAILED, message="busy"))
        else:
            self._runner.later(LOCK_RETRY_MS, lambda: self._acquire(attempt + 1))

    def _refresh_locked(self):
        renewal = self._store.get(self._renewal_key())
        cfg = self.config.current
        if not renewal:
            self._lock.unlock()
            self._forget()
            self._finish_refresh(Outcome(EXPIRED))
            return
        if not cfg.can_sign_in:
            self._lock.unlock()
            self._finish_refresh(Outcome(UNREACHABLE))
            return
        prepared = net.prepare(
            "refresh", host_set=self.host_set, gotrue_origin=cfg.gotrue_origin, apikey=cfg.publishable_key,
            body=_json({"refresh_token": renewal}),
        )

        def finished(result, error):
            try:
                if error is not None or result is None or result.status >= 500:
                    outcome = Outcome(FAILED, message=getattr(error, "kind", None))
                elif 200 <= result.status < 300:
                    data = _answer(result)
                    access, new = data.get("access_token"), data.get("refresh_token")
                    # The new renewal is stored before the new access token is used.
                    if isinstance(access, str) and isinstance(new, str) and self._store.set(self._renewal_key(), new):
                        self._access = access
                        self._tell(access)
                        outcome = Outcome(OK)
                    else:
                        self._forget()
                        outcome = Outcome(EXPIRED)
                else:
                    self._forget()
                    outcome = Outcome(EXPIRED)
            finally:
                self._lock.unlock()
            self._finish_refresh(outcome)

        self._runner.run("Mapit GIS Cloud: renew the session", lambda: self._transport.send(prepared), finished)

    def _finish_refresh(self, outcome):
        waiters, self._refresh_waiters, self._refreshing = self._refresh_waiters, [], False
        for waiter in waiters:
            waiter(outcome)

    # --- signing out ----------------------------------------------------------------------

    def sign_out(self, done):
        """Free the place, then end the session; forget it whatever happens (plan 7.2 step 6)."""
        failures = []
        install = self.install_id

        def finish():
            self._forget()
            done(Outcome(SIGNED_OUT, failures=tuple(failures)))

        def end_session():
            access = self._access
            cfg = self.config.current
            try:
                prepared = net.prepare(
                    "logout", host_set=self.host_set, gotrue_origin=cfg.gotrue_origin,
                    apikey=cfg.publishable_key, bearer=access,
                )
            except net.Refused:
                failures.append(SESSION_NOT_ENDED)
                finish()
                return

            def ended(result, error):
                if error is not None or result is None or not 200 <= result.status < 300:
                    failures.append(SESSION_NOT_ENDED)
                finish()

            self._runner.run("Mapit GIS Cloud: end the session", lambda: self._transport.send(prepared), ended)

        def removed(outcome):
            if outcome.kind != OK or not 200 <= outcome.result.status < 300:
                failures.append(PLACE_NOT_FREED)
            if self._access is None:
                failures.append(SESSION_NOT_ENDED)
                finish()
            else:
                end_session()

        def remove_place():
            self.call(
                lambda access: net.prepare(
                    "device_remove", host_set=self.host_set, bearer=access, body=devices.remove_body(install)
                ),
                removed,
                "Mapit GIS Cloud: free this computer's place",
            )

        def renewed(outcome):
            if outcome.kind == OK:
                remove_place()
            else:
                failures.extend([PLACE_NOT_FREED, SESSION_NOT_ENDED])
                finish()

        if self.access_expired():
            self.refresh(renewed)
        else:
            remove_place()

    # --- forgetting -------------------------------------------------------------------------

    def _renewal_key(self):
        return f"mapit_gis/{self.host_set.name}/{_RENEWAL}"

    def _forget(self):
        """Forget the session here: the renewal, the account, and its lists (D37)."""
        self._access = None
        self._store.remove(self._renewal_key())
        user = self.user_id
        if user:
            self._host.scoped(user, "lists").clear()
        self._host.remove("email")
        self._host.remove("user_id")
        self._tell(None)


class AuthStore:
    """QGIS's encrypted credential store (plan 9.5). A refusal is False or None, never a prompt loop."""

    def __init__(self, manager=None):
        if manager is None:
            from qgis.core import QgsApplication

            manager = QgsApplication.authManager()
        self._m = manager

    def get(self, key):
        if self._m.isDisabled():
            return None
        value = self._m.authSetting(key, None, True)
        return str(value) if value else None

    def set(self, key, value):
        if self._m.isDisabled():
            return False
        return bool(self._m.storeAuthSetting(key, value, True))

    def remove(self, key):
        if not self._m.isDisabled() and self._m.existsAuthSetting(key):
            self._m.removeAuthSetting(key)


class ProfileLock:
    """One renewal at a time across QGIS windows on one profile (D34).

    Qt's QLockFile records the holder's process and host. With stale time 0 it is
    never judged stale by age; only a lock whose holder process is gone is taken
    over (phase 1 review, outside voice C3).
    """

    def __init__(self, host_set_name, folder=None):
        from qgis.core import QgsApplication
        from qgis.PyQt.QtCore import QLockFile

        folder = folder or os.path.join(QgsApplication.qgisSettingsDirPath(), "mapit_gis")
        os.makedirs(folder, exist_ok=True)
        self._lock = QLockFile(os.path.join(folder, f"session-{host_set_name}.lock"))
        self._lock.setStaleLockTime(0)

    def try_lock(self):
        return self._lock.tryLock(0)

    def unlock(self):
        self._lock.unlock()
