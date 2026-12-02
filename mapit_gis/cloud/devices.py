"""This install's place in the organisation: its id, and what registering sends.

POST /api/devices takes { install_id, platform, model, app_version }
(cloud-platform src/app/api/devices/route.ts:12). Its 200 is not read: since
2026-10-22 it also carries `licence` ("not_needed" for a QGIS install while the
plugin only reads) and sometimes `licence_error`, and neither changes anything here.

Only a 409 is a refusal (route.ts): an old version or a full place, with the
portal's own words in `message`, undoes the sign-in. A 409 about a licence
(LICENCE_CODES, the client contract of 2026-10-22) shows the portal's words and
keeps the person signed in: they can still see the organisation and its
invitations. The plugin sends no licence evidence. Any other failure keeps the
sign-in, as on Android (MapitCloud.kt:950-951).
"""

import configparser
import json
import platform as _platform
import uuid
from pathlib import Path

PLATFORM = "qgis"
_METADATA = Path(__file__).resolve().parents[1] / "metadata.txt"


def install_id(settings):
    """This QGIS profile's install id, made once and kept (plan 9.5)."""
    existing = settings.value("install_id")
    if existing:
        return existing
    made = str(uuid.uuid4())
    settings.set_value("install_id", made)
    return made


def plugin_version():
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(_METADATA, encoding="utf-8")
    return parser.get("general", "version")


def app_version(version=None):
    """The plugin's version followed by its edition, e.g. 0.1.0QGIS (O4).

    metadata.txt is the only source of the number (phase 1 review, outside voice C4).
    """
    return f"{version or plugin_version()}QGIS"


def model(qgis_version, system=None):
    """What the roster shows for this install, e.g. "QGIS 3.44.15, macOS 15.5"."""
    return f"QGIS {qgis_version}, {system or _system_name()}"[:128]


def _system_name():
    name = _platform.system()
    if name == "Darwin":
        return f"macOS {_platform.mac_ver()[0]}".strip()
    if name == "Windows":
        return f"Windows {_platform.release()}".strip()
    return name or "unknown system"


def register_body(install, qgis_version, version=None, system=None):
    return json.dumps(
        {
            "install_id": install,
            "platform": PLATFORM,
            "model": model(qgis_version, system),
            "app_version": app_version(version),
        }
    ).encode("utf-8")


def remove_body(install):
    return json.dumps({"install_id": install}).encode("utf-8")


GENERIC_REFUSAL = "Mapit GIS Cloud did not accept this computer. Please try again later."


# A 409 about the person's licence: shown, never a reason to sign out (client contract, 2026-10-22).
LICENCE_CODES = frozenset({"evidence_required", "licence_required", "licence_in_use", "attestation_failed"})


def refusal(result):
    """(the portal's own words, whether to stay signed in) for a 409, or None if this is not one."""
    if result is None or getattr(result, "status", None) != 409:
        return None
    try:
        answer = json.loads(result.body)
    except (TypeError, ValueError):
        answer = None
    answer = answer if isinstance(answer, dict) else {}
    message, code = answer.get("message"), answer.get("error")
    words = message if isinstance(message, str) and message.strip() else GENERIC_REFUSAL
    return words, code in LICENCE_CODES


def refusal_message(result):
    """The portal's own words for a 409 refusal, or None if this is not one."""
    found = refusal(result)
    return found[0] if found else None
