"""Every sentence the person reads, in one place, in the apps' words (plan 7, D35).

Each is marked with QT_TRANSLATE_NOOP so pylupdate finds it, and shown through
QCoreApplication.translate("MapitGis", ...) by say(), so a language can be added
later with a translation file alone. Phase 1 ships in English. Placeholders are
Qt's %1, %2 (Android's %1$s). The source of each sentence is in
docs/research/2026-09-29/mobile-cloud-ux.md; the few the apps do not have are
marked "ours". test_dock.py fails if the dock shows a sentence from anywhere else.
"""

import re

CONTEXT = "MapitGis"


def QT_TRANSLATE_NOOP(_context, text):  # noqa: N802 (the name pylupdate looks for)
    return text


def say(text, *values):
    """The sentence in the person's language, with its placeholders filled."""
    try:
        from qgis.PyQt.QtCore import QCoreApplication

        text = QCoreApplication.translate(CONTEXT, text)
    except ImportError:  # plain-Python tests
        pass
    return re.sub(r"%(\d)", lambda m: str(values[int(m.group(1)) - 1]), text) if values else text


# --- the dock and the account (plan 7.1, 7.2) ----------------------------------------------------

DOCK_TITLE = QT_TRANSLATE_NOOP("MapitGis", "Mapit GIS Cloud")
NOT_SIGNED_IN = QT_TRANSLATE_NOOP("MapitGis", "Not signed in")
SIGNED_IN_AS = QT_TRANSLATE_NOOP("MapitGis", "Signed in as %1")  # Android S:2604, without the organisation
SIGN_IN = QT_TRANSLATE_NOOP("MapitGis", "Sign in")
SIGN_OUT = QT_TRANSLATE_NOOP("MapitGis", "Sign out")
SIGN_IN_HINT = QT_TRANSLATE_NOOP(
    "MapitGis",
    "Mapit GIS Cloud is built for teams. If your organisation has invited you, sign in with the email "
    "address the invitation went to. We will email you a code. Signing in never creates an account: "
    "an account comes from accepting your organisation's invitation.",
)  # cloud-platform client contract, 2026-10-22, without the line on collecting: QGIS only reads
EMAIL_ADDRESS = QT_TRANSLATE_NOOP("MapitGis", "Email address")
CONTINUE = QT_TRANSLATE_NOOP("MapitGis", "Continue")
NEXT_CODE_IN = QT_TRANSLATE_NOOP("MapitGis", "You can ask for another code in %1 seconds.")  # ours (D7)
ENTER_YOUR_CODE = QT_TRANSLATE_NOOP("MapitGis", "Enter your code")
CODE_SENT = QT_TRANSLATE_NOOP(
    "MapitGis", "If there is a Mapit GIS Cloud account for %1, we have sent it a code. It expires in 15 minutes."
)  # the portal's, D18
SIX_DIGIT_CODE = QT_TRANSLATE_NOOP("MapitGis", "6-digit code")
BACK = QT_TRANSLATE_NOOP("MapitGis", "Back")
CODE_NOT_VALID = QT_TRANSLATE_NOOP("MapitGis", "That code was not valid. Please check it and try again.")
WAIT_A_MINUTE = QT_TRANSLATE_NOOP("MapitGis", "Please wait a minute before asking for another code.")
CANNOT_REACH = QT_TRANSLATE_NOOP(
    "MapitGis", "Mapit GIS Cloud cannot be reached. Please check your connection and try again."
)  # ours
SIGN_IN_NOT_OFFERED = QT_TRANSLATE_NOOP(
    "MapitGis", "Mapit GIS Cloud does not offer signing in from QGIS yet."
)  # ours: app-config answered without a sign-in address and key
SOMETHING_WENT_WRONG = QT_TRANSLATE_NOOP("MapitGis", "Something went wrong. Please try again.")  # the portal's
NOT_KEPT = QT_TRANSLATE_NOOP(
    "MapitGis", "QGIS could not keep your sign-in in its password store, so you are not signed in."
)  # ours
SESSION_EXPIRED = QT_TRANSLATE_NOOP("MapitGis", "Your session expired. Please sign in again.")
BUSY = QT_TRANSLATE_NOOP(
    "MapitGis", "Another QGIS window is renewing your sign-in. Please try again in a moment."
)  # ours (D34)
SIGNED_OUT_PLACE_KEPT = QT_TRANSLATE_NOOP(
    "MapitGis",
    "Signed out. Mapit GIS Cloud could not be told, so this computer may still count towards your "
    "organisation's devices: an admin can remove it on the roster.",
)  # ours, plan 7.2 step 6
SIGNED_OUT_SESSION_KEPT = QT_TRANSLATE_NOOP(
    "MapitGis", "Signed out here. The session could not be ended on the server."
)  # ours, plan 7.2 step 6

# --- invitations and the organisation (plan 7.3) --------------------------------------------------

INVITATIONS = QT_TRANSLATE_NOOP("MapitGis", "Invitations")
INVITED_YOU = QT_TRANSLATE_NOOP("MapitGis", "%1 invited you")
ROLE_CONTRIBUTOR = QT_TRANSLATE_NOOP(
    "MapitGis", "You'll collect in the field, and your survey activity appears on the team's board."
)
ROLE_MANAGER = QT_TRANSLATE_NOOP(
    "MapitGis", "You'll run the team's projects and its people, and publish and share its data."
)
ROLE_VIEWER = QT_TRANSLATE_NOOP("MapitGis", "You'll be able to read what the team shares with you.")
ANSWER_ELSEWHERE = QT_TRANSLATE_NOOP("MapitGis", "Answer it in the Mapit GIS app or from the invitation email.")
YOUR_ORGANISATION = QT_TRANSLATE_NOOP("MapitGis", "Your organisation")
ACTIVE_MEMBER = QT_TRANSLATE_NOOP("MapitGis", "Active member")
WAITING_FOR_APPROVAL = QT_TRANSLATE_NOOP("MapitGis", "Waiting for your manager to approve you.")
MEMBERSHIP_PAUSED = QT_TRANSLATE_NOOP("MapitGis", "Membership paused: subscription lapsed.")
CHANGE = QT_TRANSLATE_NOOP("MapitGis", "Change")
NO_ORGANISATION = QT_TRANSLATE_NOOP(
    "MapitGis", "You are not in any organisation yet. Your admin or manager can invite you."
)  # iOS's, plan 7.3
LAST_HEARD = QT_TRANSLATE_NOOP("MapitGis", "Showing what we last heard")

# --- Cloud Content (plan 7.4; phase 2b, docs/phase-2b.md 4.4) -------------------------------------

CLOUD_CONTENT = QT_TRANSLATE_NOOP("MapitGis", "Cloud Content")  # the owner's name for it, 2026-10-09
PROJECTS = QT_TRANSLATE_NOOP("MapitGis", "Projects")
WEB_MAPS = QT_TRANSLATE_NOOP("MapitGis", "Web maps")
WFS = QT_TRANSLATE_NOOP("MapitGis", "WFS")
LOADING_CONTENT = QT_TRANSLATE_NOOP("MapitGis", "Loading cloud content")  # ours
NO_WEB_MAPS = QT_TRANSLATE_NOOP("MapitGis", "No web maps are shared with you yet.")  # ours
NO_WFS = QT_TRANSLATE_NOOP("MapitGis", "No WFS are shared with you yet.")  # ours
ADD_TO_MAP = QT_TRANSLATE_NOOP("MapitGis", "Add to map")  # ours
ADDING_TO_MAP = QT_TRANSLATE_NOOP("MapitGis", "Adding %1 to the map.")  # ours
WEB_MAP_ADDED = QT_TRANSLATE_NOOP(
    "MapitGis",
    "%1 is on the map. Its layers draw from Mapit GIS Cloud while you are signed in. The web map's basemap is not included.",
)  # ours (D60)
WFS_ADDED = QT_TRANSLATE_NOOP(
    "MapitGis", "%1 is on the map. Its layers read from Mapit GIS Cloud while you are signed in. They cannot be edited."
)  # ours
LAYERS_NOT_DRAWN = QT_TRANSLATE_NOOP("MapitGis", "These layers could not be added: %1.")  # ours
CONTENT_GONE = QT_TRANSLATE_NOOP("MapitGis", "%1 is no longer shared with you, or was deleted.")  # ours (D62)
WFS_NOT_READY = QT_TRANSLATE_NOOP("MapitGis", "Mapit GIS Cloud is still preparing %1. Please try again in a moment.")  # ours
NOTHING_TO_DRAW = QT_TRANSLATE_NOOP("MapitGis", "There is nothing in %1 that QGIS can draw.")  # ours
LAYER_SIGN_IN_NOT_KEPT = QT_TRANSLATE_NOOP(
    "MapitGis", "QGIS could not keep your sign-in for these layers in its password store, so nothing was added."
)  # ours (D53)
AUTH_ID_TAKEN = QT_TRANSLATE_NOOP(
    "MapitGis",
    "QGIS already has an authentication setting called %1 that is not Mapit GIS Cloud's, so nothing was added. "
    "Rename or remove it in QGIS's Authentication settings.",
)  # ours (D57)
LAYERS_TAKEN_OFF = QT_TRANSLATE_NOOP(
    "MapitGis", "Your Mapit GIS Cloud layers were taken off the map, since you are no longer signed in."
)  # ours (D56)
IN_THIS_ORGANISATION = QT_TRANSLATE_NOOP("MapitGis", "In this organisation")
REFRESH = QT_TRANSLATE_NOOP("MapitGis", "Refresh")
NO_PROJECTS = QT_TRANSLATE_NOOP(
    "MapitGis",
    "No cloud projects you can see yet. A project is private to whoever uploaded it until a "
    "manager shares it on the portal.",
)
VIEWER_NO_PROJECTS = QT_TRANSLATE_NOOP(
    "MapitGis",
    "As a viewer you read what your organisation publishes for you, not project files, so there "
    "are no cloud projects to download here.",
)  # ours, plan 7.4 and D33

DOWNLOAD = QT_TRANSLATE_NOOP("MapitGis", "Download")
OPEN = QT_TRANSLATE_NOOP("MapitGis", "Open")
DOWNLOAD_AGAIN = QT_TRANSLATE_NOOP("MapitGis", "Download again")
CANCEL = QT_TRANSLATE_NOOP("MapitGis", "Cancel")
CHOOSE_FOLDER = QT_TRANSLATE_NOOP("MapitGis", "Choose where to keep Mapit GIS Cloud copies")  # ours
KEPT_TO_VIEW = QT_TRANSLATE_NOOP("MapitGis", "%1 is on this computer to view. Changes made to it are never sent.")
ALREADY_LATEST = QT_TRANSLATE_NOOP("MapitGis", "Your copy is already the latest.")
OLD_COPY_KEPT = QT_TRANSLATE_NOOP(
    "MapitGis", "Your earlier copy, %1, has changes made on this computer. It is kept as it was."
)  # ours, D11 and C7
DOWNLOAD_INCOMPLETE = QT_TRANSLATE_NOOP("MapitGis", "The download did not finish. Please try again.")
NOT_THIS_PROJECT = QT_TRANSLATE_NOOP(
    "MapitGis", "What arrived was not this cloud project, so it was not kept."
)  # ours
NOT_SAVED = QT_TRANSLATE_NOOP(
    "MapitGis", "The copy could not be saved in %1. Please check there is room there and try again."
)  # ours
NO_DOWNLOAD_ROLE = QT_TRANSLATE_NOOP("MapitGis", "Your organisation does not let you download this project.")  # ours
ORGANISATION_NOT_ACTIVE = QT_TRANSLATE_NOOP(
    "MapitGis", "This organisation's subscription does not allow this. Its admin can renew it on the web portal."
)  # the service's
PROJECT_GONE = QT_TRANSLATE_NOOP("MapitGis", "This project is no longer in Mapit GIS Cloud.")  # ours
QGIS_WRITES_OFF = QT_TRANSLATE_NOOP(
    "MapitGis", "Your organisation has not switched on sending changes from QGIS."
)  # ours, only when the service's 403 qgis_writes_off carries no words
LICENCE_REQUIRED = QT_TRANSLATE_NOOP(
    "MapitGis", "Collecting data in the field needs Mapit Pro or Pro+."
)  # the client contract's, only when the service's 403 licence_required carries no words
PROJECT_DELETED = QT_TRANSLATE_NOOP("MapitGis", "This project was deleted by your organisation.")  # the service's
PROJECT_BUSY = QT_TRANSLATE_NOOP(
    "MapitGis", "Mapit GIS Cloud is busy with this project. Please try again in a moment."
)  # ours
GET_THE_LATEST = QT_TRANSLATE_NOOP("MapitGis", "Get the latest")  # ours (phase-2.md 4.4)
GETTING_THE_LATEST = QT_TRANSLATE_NOOP(
    "MapitGis", "Getting the latest. The map is paused until it is done."
)  # ours (D49)
NOW_THE_LATEST = QT_TRANSLATE_NOOP("MapitGis", "%1 now has the latest from Mapit GIS Cloud.")  # ours
NOW_THE_LATEST_RELEASE = QT_TRANSLATE_NOOP("MapitGis", "%1 now has the latest from Mapit GIS Cloud, release %2.")  # ours
LAYER_REMOVED = QT_TRANSLATE_NOOP(
    "MapitGis", 'The layer "%1" was removed from the project in Mapit GIS Cloud, so it is no longer in this copy or on the map.'
)  # ours (structure-editor-plan.md, contract 5)
LAYERS_REMOVED = QT_TRANSLATE_NOOP(
    "MapitGis", "These layers were removed from the project in Mapit GIS Cloud, so they are no longer in this copy or on the map: %1."
)  # ours
RETIRED_LAYER = QT_TRANSLATE_NOOP("MapitGis", "%1 (retired)")  # ours: a layer kept for reference that takes no new work (contract 4)
LOCAL_CHANGES_KEPT = QT_TRANSLATE_NOOP(
    "MapitGis",
    "This copy has changes made on this computer, which are never sent, so it cannot be brought up "
    "to date. Download again for a fresh copy; this one is kept.",
)  # ours (D47)
DOWNLOAD_AGAIN_INSTEAD = QT_TRANSLATE_NOOP(
    "MapitGis", "This copy can no longer be brought up to date. Download again for a fresh copy."
)  # ours
COPY_DAMAGED = QT_TRANSLATE_NOOP(
    "MapitGis",
    "This copy of %1 is damaged and can no longer be brought up to date. Download again for a fresh copy.",
)  # ours (phase-3.md D7)
COPY_IN_USE = QT_TRANSLATE_NOOP(
    "MapitGis", "Another QGIS window is bringing this copy up to date. Please try again in a moment."
)  # ours
SET_ASIDE = QT_TRANSLATE_NOOP(
    "MapitGis", "%1 could not be checked, so it was renamed and is not treated as a Mapit GIS Cloud copy."
)  # ours, C6


def role_sentence(role):
    """The invitation's role sentence (Android S:2426-2428; any other role takes the contributor's).

    There is no publisher role since 2026-10-21 (cloud-platform); a manager had no sentence and
    read the contributor's until then."""
    if role == "project_manager":
        return ROLE_MANAGER
    if role == "viewer":
        return ROLE_VIEWER
    return ROLE_CONTRIBUTOR


def status_sentence(status):
    return {"active": ACTIVE_MEMBER, "pending": WAITING_FOR_APPROVAL, "paused": MEMBERSHIP_PAUSED}.get(status)


def all_sentences():
    """Every sentence in this module, for the test that the dock shows only these."""
    return [value for name, value in globals().items() if name.isupper() and isinstance(value, str) and name != "CONTEXT"]
