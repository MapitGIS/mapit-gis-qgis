"""The Mapit GIS Cloud dock (plan 7.1 to 7.4), built in code: no .ui file, no compiled resources.

Sections in Android's order: the account, Invitations, Your organisation, then
Cloud Content in three parts: Projects, Web maps and WFS (phase 2b). The session and the lists are the truth; render() redraws every
section from them. Every call runs in a task through the session, so the dock
never blocks QGIS. Every sentence comes from ui/strings.py through say() (D35);
names, titles and the portal's own refusal words are shown as plain text, never
as rich text, since other people choose them.
"""

from qgis.PyQt.QtCore import Qt, QTimer
from qgis.PyQt.QtGui import QFont
from qgis.PyQt.QtWidgets import (
    QDockWidget,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

import html
import os

from .. import copies as cloud_copies
from .. import download as cloud_download
from .. import latest as cloud_latest
from .. import layers as cloud_layers
from .. import net
from ..cloud import lists as cloud_lists
from ..cloud import session as cloud_session
from . import strings as S
from .strings import say

EMAIL_STEP, CODE_STEP, SPENT_STEP = 0, 1, 2


def removed_sentence(removed):
    """The layers a release removed, named, or None."""
    if not removed:
        return None
    if len(removed) == 1:
        return say(S.LAYER_REMOVED, removed[0])
    return say(S.LAYERS_REMOVED, ", ".join(removed))


def _label(text="", heading=False, muted=False):
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setWordWrap(True)
    label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    if heading:
        font = QFont(label.font())
        font.setBold(True)
        label.setFont(font)
    if muted:
        label.setEnabled(False)
    return label


CARD_STYLE = "QFrame#mapitCard { border: 1px solid palette(mid); border-radius: 6px; }"
ICON_PROJECTS = "/mGeoPackage.svg"  # QGIS's own theme icons
ICON_WEB_MAPS = "/mLayoutItemMap.svg"
ICON_WFS = "/mIconWfs.svg"
# The sync service's refusals shown in its own words (geopackage-service, client contract 2026-10-22):
# none signs out, and nothing on this computer is lost.
_SERVICE_OWN_WORDS = frozenset({"device_not_registered", "qgis_writes_off", "licence_required"})


def _section_heading(text):
    """A section's heading: bold and a little larger than the text under it."""
    label = _label(text, heading=True)
    font = QFont(label.font())
    font.setPointSizeF(font.pointSizeF() + 1.5)
    label.setFont(font)
    return label


def _icon(name, size=16):
    """A QGIS theme icon, or an empty space of its size where QGIS has none."""
    label = QLabel()
    label.setFixedSize(size, size)
    try:
        from qgis.core import QgsApplication

        icon = QgsApplication.getThemeIcon(name)
    except Exception:  # noqa: BLE001 (an icon is decoration; the panel works without one)
        return label
    if not icon.isNull():
        label.setPixmap(icon.pixmap(size, size))
    return label


def _card():
    """A bordered box that holds one part of a section."""
    card = QFrame()
    card.setObjectName("mapitCard")
    card.setStyleSheet(CARD_STYLE)
    layout = QVBoxLayout(card)
    layout.setContentsMargins(8, 6, 8, 8)
    layout.setSpacing(4)
    return card, layout


def _clear(layout):
    while layout.count():
        item = layout.takeAt(0)
        widget = item.widget()
        if widget is not None:
            # Out of the dock now; deleteLater alone would leave it drawn until the next loop.
            widget.hide()
            widget.setParent(None)
            widget.deleteLater()


class MapitCloudDock(QDockWidget):
    def __init__(self, session, lists, runner, transport, copies, downloads, parent=None, choose_folder=None,
                 layers=None):
        super().__init__(say(S.DOCK_TITLE), parent)
        self.setObjectName("MapitCloudDock")
        self.session = session
        self.lists = lists
        self.copies = copies
        self.downloads = downloads
        self.layers = layers  # the LayerKeeper: web maps and WFS on the map (phase 2b)
        self._adding = set()  # content ids being added to the map
        self._runner = runner
        self._transport = transport
        self._choose_folder = choose_folder or self._ask_for_folder
        self._bars = {}  # project id -> its progress bar, while it downloads
        self._busy = False
        self._messages = []  # sentences for the message line, already in the person's language
        self._step = EMAIL_STEP
        self._code_email = None
        self._projects_loading = False
        self._opened = False
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self.render)
        self._build()
        self.visibilityChanged.connect(self._on_visible)
        self.render()

    # --- building ---------------------------------------------------------------------------

    def _build(self):
        body = QWidget()
        column = QVBoxLayout(body)
        column.setAlignment(Qt.AlignmentFlag.AlignTop)

        account = QHBoxLayout()
        self.status_label = _label()
        self.status_label.setObjectName("mapitStatus")
        self.sign_out_button = QPushButton(say(S.SIGN_OUT))
        self.sign_out_button.setObjectName("mapitSignOut")
        self.sign_out_button.clicked.connect(self._sign_out)
        account.addWidget(self.status_label, 1)
        account.addWidget(self.sign_out_button)
        column.addLayout(account)

        self.message_label = _label()
        self.message_label.setObjectName("mapitMessage")
        self.message_label.setContentsMargins(0, 2, 0, 6)  # plain text under the account line, no box
        column.addWidget(self.message_label)

        column.addWidget(self._build_sign_in())

        self.invitations_box = QWidget()
        invitations = QVBoxLayout(self.invitations_box)
        invitations.setContentsMargins(0, 8, 0, 0)
        invitations.addWidget(_section_heading(say(S.INVITATIONS)))
        self.invitations_list = QVBoxLayout()
        invitations.addLayout(self.invitations_list)
        column.addWidget(self.invitations_box)

        self.org_box = QWidget()
        org = QVBoxLayout(self.org_box)
        org.setContentsMargins(0, 8, 0, 0)
        org_head = QHBoxLayout()
        org_head.addWidget(_section_heading(say(S.YOUR_ORGANISATION)), 1)
        self.change_button = QToolButton()
        self.change_button.setObjectName("mapitChange")
        self.change_button.setText(say(S.CHANGE))
        self.change_button.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.change_menu = QMenu(self.change_button)
        self.change_button.setMenu(self.change_menu)
        org_head.addWidget(self.change_button)
        org.addLayout(org_head)
        org_card, org_inside = _card()
        self.org_name = _label(heading=True)
        self.org_name.setObjectName("mapitOrgName")
        self.org_status = _label(muted=True)
        self.org_status.setObjectName("mapitOrgStatus")
        self.org_last_heard = _label(say(S.LAST_HEARD), muted=True)
        for widget in (self.org_name, self.org_status, self.org_last_heard):
            org_inside.addWidget(widget)
        org.addWidget(org_card)
        column.addWidget(self.org_box)

        self.projects_box = QWidget()
        projects = QVBoxLayout(self.projects_box)
        projects.setContentsMargins(0, 12, 0, 0)
        projects.setSpacing(8)
        projects_head = QHBoxLayout()
        projects_head.addWidget(_section_heading(say(S.CLOUD_CONTENT)), 1)
        self.refresh_button = QPushButton(say(S.REFRESH))
        self.refresh_button.setObjectName("mapitRefresh")
        self.refresh_button.clicked.connect(self.refresh_all)
        projects_head.addWidget(self.refresh_button)
        projects.addLayout(projects_head)
        self.projects_subheading = _label(say(S.IN_THIS_ORGANISATION), muted=True)
        projects.addWidget(self.projects_subheading)
        self.content_loading = _label(say(S.LOADING_CONTENT), muted=True)
        self.content_loading.setObjectName("mapitContentLoading")
        projects.addWidget(self.content_loading)
        # Three parts in the owner's order, each a card: Projects, Web maps, WFS.
        (self.projects_part, self.projects_heading, self.projects_count, self.projects_sentence,
         self.projects_list) = self._part(S.PROJECTS, "mapitPartProjects", ICON_PROJECTS, projects)
        self.projects_sentence.setObjectName("mapitProjectsSentence")
        (self.web_maps_part, self.web_maps_heading, self.web_maps_count, self.web_maps_sentence,
         self.web_maps_list) = self._part(S.WEB_MAPS, "mapitPartWebMaps", ICON_WEB_MAPS, projects)
        self.web_maps_sentence.setObjectName("mapitWebMapsSentence")
        (self.wfs_part, self.wfs_heading, self.wfs_count, self.wfs_sentence,
         self.wfs_list) = self._part(S.WFS, "mapitPartWfs", ICON_WFS, projects)
        self.wfs_sentence.setObjectName("mapitWfsSentence")
        self.projects_last_heard = _label(say(S.LAST_HEARD), muted=True)
        projects.addWidget(self.projects_last_heard)
        column.addWidget(self.projects_box)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidget(body)
        self.setWidget(scroll)

    @staticmethod
    def _part(sentence, name, icon, into):
        """One part of Cloud Content as a card: icon, heading and count over a rule, then a
        sentence when there is nothing to list, then the rows."""
        card, inside = _card()
        head_box = QWidget()
        head_box.setObjectName(name + "Head")
        head = QHBoxLayout(head_box)
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(6)
        head.addWidget(_icon(icon))
        heading = _label(say(sentence), heading=True)
        heading.setObjectName(name)
        font = QFont(heading.font())
        font.setCapitalization(QFont.Capitalization.AllUppercase)
        font.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 105)
        heading.setFont(font)
        head.addWidget(heading, 1)
        count = _label(muted=True)
        count.setObjectName(name + "Count")
        head.addWidget(count)
        inside.addWidget(head_box)
        rule = QFrame()
        rule.setObjectName(name + "Rule")
        rule.setFrameShape(QFrame.Shape.HLine)
        rule.setFrameShadow(QFrame.Shadow.Sunken)
        inside.addWidget(rule)
        empty = _label(muted=True)
        inside.addWidget(empty)
        rows = QVBoxLayout()
        rows.setSpacing(2)
        inside.addLayout(rows)
        into.addWidget(card)
        return card, heading, count, empty, rows

    def _build_sign_in(self):
        self.sign_in_box = QStackedWidget()

        email_page = QWidget()
        email = QVBoxLayout(email_page)
        email.setContentsMargins(0, 8, 0, 0)
        email.addWidget(_label(say(S.SIGN_IN), heading=True))
        email.addWidget(_label(say(S.SIGN_IN_HINT)))
        email.addWidget(_label(say(S.EMAIL_ADDRESS)))
        self.email_edit = QLineEdit()
        self.email_edit.setObjectName("mapitEmail")
        self.email_edit.returnPressed.connect(self._continue)
        self.email_edit.textChanged.connect(self.render)
        email.addWidget(self.email_edit)
        self.continue_button = QPushButton(say(S.CONTINUE))
        self.continue_button.setObjectName("mapitContinue")
        self.continue_button.clicked.connect(self._continue)
        email.addWidget(self.continue_button)
        self.wait_label = _label(muted=True)
        email.addWidget(self.wait_label)
        email.addStretch(1)

        code_page = QWidget()
        code = QVBoxLayout(code_page)
        code.setContentsMargins(0, 8, 0, 0)
        self.code_heading = _label(say(S.ENTER_YOUR_CODE), heading=True)
        code.addWidget(self.code_heading)
        self.code_sent_label = _label()
        code.addWidget(self.code_sent_label)
        self.code_caption = _label(say(S.SIX_DIGIT_CODE))
        code.addWidget(self.code_caption)
        self.code_edit = QLineEdit()
        self.code_edit.setObjectName("mapitCode")
        self.code_edit.setMaxLength(12)
        self.code_edit.returnPressed.connect(self._verify)
        self.code_edit.textChanged.connect(self.render)
        code.addWidget(self.code_edit)
        buttons = QHBoxLayout()
        self.back_button = QPushButton(say(S.BACK))
        self.back_button.setObjectName("mapitBack")
        self.back_button.clicked.connect(self._back)
        self.verify_button = QPushButton(say(S.SIGN_IN))
        self.verify_button.setObjectName("mapitVerify")
        self.verify_button.clicked.connect(self._verify)
        buttons.addWidget(self.back_button)
        buttons.addStretch(1)
        buttons.addWidget(self.verify_button)
        code.addLayout(buttons)
        code.addStretch(1)

        self.sign_in_box.addWidget(email_page)
        self.sign_in_box.addWidget(code_page)
        return self.sign_in_box

    # --- drawing ----------------------------------------------------------------------------

    def render(self):
        signed_in = self.session.signed_in
        self.status_label.setText(say(S.SIGNED_IN_AS, self.session.email) if signed_in else say(S.NOT_SIGNED_IN))
        self.sign_out_button.setVisible(signed_in)
        self.sign_out_button.setEnabled(not self._busy)
        self.message_label.setText(" ".join(self._messages))
        self.message_label.setVisible(bool(self._messages))
        self.sign_in_box.setVisible(not signed_in)
        if signed_in:
            self._timer.stop()  # the code wait is over; redraws come from events alone
        else:
            self._render_sign_in()
        heard = signed_in and self.lists.memberships is not None
        self._render_invitations(signed_in)
        self.org_box.setVisible(heard)
        self.projects_box.setVisible(False)
        if heard:
            self._render_organisation()

    def _render_sign_in(self):
        self.sign_in_box.setCurrentIndex(EMAIL_STEP if self._step == EMAIL_STEP else CODE_STEP)
        wait = self.session.seconds_until_next_code()
        self.continue_button.setEnabled(not self._busy and not wait and bool(self.email_edit.text().strip()))
        self.wait_label.setText(say(S.NEXT_CODE_IN, wait) if wait else "")
        self.wait_label.setVisible(bool(wait))
        if not wait:
            self._timer.stop()
        elif not self._timer.isActive():
            # A wait on show keeps counting down whatever stopped the timer: a refused sign-in
            # is signed in for a moment, which stops it, and Back would freeze the count.
            self._timer.start()
        spent = self._step == SPENT_STEP
        self.code_sent_label.setText(say(S.CODE_SENT, self._code_email or ""))
        self.code_sent_label.setVisible(not spent)
        # A refused sign-in spends the code: its words, then only Back.
        for widget in (self.code_heading, self.code_caption, self.code_edit, self.verify_button):
            widget.setVisible(not spent)
        self.verify_button.setEnabled(not self._busy and bool(self.code_edit.text().strip()))
        self.back_button.setEnabled(not self._busy)

    def _render_invitations(self, signed_in):
        _clear(self.invitations_list)
        invitations = (self.lists.invitations or []) if signed_in else []
        self.invitations_box.setVisible(bool(invitations))
        for invitation in invitations:
            self.invitations_list.addWidget(_label(invitation.org_name, heading=True))
            if invitation.invited_by:
                self.invitations_list.addWidget(_label(say(S.INVITED_YOU, invitation.invited_by)))
            self.invitations_list.addWidget(_label(say(S.role_sentence(invitation.role))))
            self.invitations_list.addWidget(_label(say(S.ANSWER_ELSEWHERE), muted=True))

    def _render_organisation(self):
        membership = self.lists.working()
        account_last_heard = "account" in self.lists.last_heard
        self.org_last_heard.setVisible(account_last_heard)
        active = self.lists.active_memberships()
        self.change_menu.clear()
        for other in active:
            action = self.change_menu.addAction(other.org_name)
            action.setCheckable(True)
            action.setChecked(membership is not None and other.org_id == membership.org_id)
            action.triggered.connect(lambda _checked=False, org_id=other.org_id: self._choose(org_id))
        self.change_button.setVisible(len(active) > 1)
        self.change_button.setEnabled(not self._busy)
        if membership is None:
            self.org_name.setText(say(S.NO_ORGANISATION))
            self.org_status.setVisible(False)
            return
        self.org_name.setText(membership.org_name)
        self.org_status.setText(say(S.status_sentence(membership.status) or S.ACTIVE_MEMBER))
        self.org_status.setVisible(True)
        self.projects_box.setVisible(True)
        self._render_projects(membership)

    def _render_projects(self, membership):
        for layout in (self.projects_list, self.web_maps_list, self.wfs_list):
            _clear(layout)
        self.refresh_button.setEnabled(not self._busy)
        self.projects_last_heard.setVisible("projects" in self.lists.last_heard)
        heard = self.lists.projects_org == membership.org_id
        active = membership.status == cloud_lists.ACTIVE
        # The Projects card's head; for a pending or paused membership the card holds one sentence.
        project_head = (self.findChild(QWidget, "mapitPartProjectsHead"), self.findChild(QFrame, "mapitPartProjectsRule"))
        if not active:
            # Nothing is asked for a pending or paused membership (D33): one sentence, no parts.
            self.projects_subheading.setVisible(False)
            self.content_loading.setVisible(False)
            self.projects_sentence.setText(say(S.status_sentence(membership.status) or S.WAITING_FOR_APPROVAL))
            self.projects_sentence.setEnabled(True)
            self.projects_sentence.setVisible(True)
            for widget in project_head + (self.web_maps_part, self.wfs_part, self.projects_last_heard):
                widget.setVisible(False)
            return
        self.projects_subheading.setVisible(True)
        self.content_loading.setVisible(not heard and self._projects_loading)
        for widget in project_head + (self.web_maps_part, self.wfs_part):
            widget.setVisible(True)
        self.projects_sentence.setEnabled(False)

        # Projects: a viewer reads, never downloads (D33); everyone else, the cloud projects.
        if membership.role == cloud_lists.VIEWER:
            sentence = S.VIEWER_NO_PROJECTS
        elif heard and not self.lists.projects:
            sentence = S.NO_PROJECTS
        else:
            sentence = None
        self.projects_sentence.setText(say(sentence) if sentence else "")
        self.projects_sentence.setVisible(sentence is not None)
        self._bars = {}
        shown_projects = (self.lists.projects or []) if membership.role != cloud_lists.VIEWER and heard else []
        self.projects_count.setText(str(len(shown_projects)) if shown_projects else "")
        for project in shown_projects:
            self.projects_list.addWidget(self._project_row(project, membership.org_id))

        # Web maps and WFS: whatever is shared with the person, viewers included (D54).
        for items, sentence_label, count, empty, layout, kind in (
            (self.lists.web_maps, self.web_maps_sentence, self.web_maps_count, S.NO_WEB_MAPS, self.web_maps_list,
             cloud_lists.WEB_MAPS),
            (self.lists.wfs, self.wfs_sentence, self.wfs_count, S.NO_WFS, self.wfs_list, cloud_lists.WFS),
        ):
            shown = items if heard else None
            sentence_label.setText(say(empty) if shown == [] else "")
            sentence_label.setVisible(shown == [])
            count.setText(str(len(shown)) if shown else "")
            for item in shown or []:
                layout.addWidget(self._content_row(item, kind))

    def _project_row(self, project, org_id):
        """A project: its title, and its buttons on the same line, as the other rows."""
        row = QWidget()
        line = QHBoxLayout(row)
        line.setContentsMargins(0, 2, 0, 2)
        title = _label(project.title)
        title.setObjectName("mapitProject")
        line.addWidget(title, 1, Qt.AlignmentFlag.AlignVCenter)
        if project.id in self.downloads.running:
            bar = QProgressBar()
            bar.setObjectName("mapitProgress")
            bar.setMaximumWidth(120)
            bar.setRange(0, 0)  # busy until the length is known
            self._bars[project.id] = bar
            line.addWidget(bar)
            line.addWidget(self._button(S.CANCEL, "mapitCancel", lambda: self._cancel(project.id)))
            return row
        newest = self._newest_copy(project.id)
        if newest is None:
            line.addWidget(self._button(S.DOWNLOAD, "mapitDownload", lambda: self._download(project, org_id, False)))
        else:
            line.addWidget(self._button(S.OPEN, "mapitOpen", lambda: self._open(newest, project)))
            line.addWidget(self._button(S.GET_THE_LATEST, "mapitGetLatest", lambda: self._get_latest(project)))
            line.addWidget(self._button(
                S.DOWNLOAD_AGAIN, "mapitDownloadAgain", lambda: self._download(project, org_id, True)))
        return row

    def _content_row(self, item, kind):
        """A web map or a WFS: its title, and Add to map (phase 2b)."""
        row = QWidget()
        line = QHBoxLayout(row)
        line.setContentsMargins(0, 2, 0, 2)
        title = _label(item.title)
        title.setObjectName("mapitWebMap" if kind == cloud_lists.WEB_MAPS else "mapitWfs")
        line.addWidget(title, 1, Qt.AlignmentFlag.AlignVCenter)
        button = self._button(S.ADD_TO_MAP, "mapitAddToMap", lambda: self._add_to_map(item, kind))
        button.setEnabled(not self._busy and self.layers is not None and item.id not in self._adding)
        line.addWidget(button)
        return row

    def _button(self, sentence, name, action):
        button = QPushButton(say(sentence))
        button.setObjectName(name)
        button.setEnabled(not self._busy)
        button.clicked.connect(lambda _checked=False: action())
        return button

    def _newest_copy(self, project_id):
        found = [c for c in self.copies.for_project(self.session.host_set.name, project_id) if os.path.exists(c.path)]
        return found[-1] if found else None

    # --- web maps and WFS on the map (phase 2b) ----------------------------------------------

    def _add_to_map(self, item, kind):
        if self.layers is None or self._busy or item.id in self._adding:
            return
        self._adding.add(item.id)
        self._say(say(S.ADDING_TO_MAP, item.title))
        add = self.layers.add_web_map if kind == cloud_lists.WEB_MAPS else self.layers.add_wfs
        add(item, lambda outcome: self._added(item, kind, outcome))

    def _added(self, item, kind, outcome):
        self._adding.discard(item.id)
        lay = cloud_layers
        title = outcome.title or item.title
        skipped = say(S.LAYERS_NOT_DRAWN, ", ".join(outcome.skipped)) if outcome.skipped else None
        if outcome.kind == lay.ADDED:
            self._say(say(S.WEB_MAP_ADDED if kind == cloud_lists.WEB_MAPS else S.WFS_ADDED, title), skipped)
        elif outcome.kind == lay.GONE:
            self._say(say(S.CONTENT_GONE, title))
        elif outcome.kind == lay.NOT_READY:
            self._say(say(S.WFS_NOT_READY, title))
        elif outcome.kind == lay.NOTHING:
            self._say(say(S.NOTHING_TO_DRAW, title), skipped)
        elif outcome.kind == lay.NOT_KEPT:
            self._say(say(S.LAYER_SIGN_IN_NOT_KEPT))
        elif outcome.kind == lay.FOREIGN:
            self._say(say(S.AUTH_ID_TAKEN, self.layers.auth.id))
        elif outcome.kind == lay.EXPIRED:
            self._expired()
        elif outcome.kind == lay.UNREACHABLE:
            self._say(say(S.CANNOT_REACH))
        else:
            self._say(say(S.SOMETHING_WENT_WRONG))

    def layers_taken_off(self, _unused=None):
        """The LayerKeeper took the Mapit layers off the map (D56)."""
        sentence = say(S.LAYERS_TAKEN_OFF)
        self._messages = [m for m in self._messages if m] + [sentence]
        self.render()
        self._notify(sentence)

    # --- opening ------------------------------------------------------------------------------

    def _on_visible(self, visible):
        if not visible:
            self._timer.stop()
        if visible and not self._opened:
            self._opened = True
            self.open()

    def open(self):
        """The first time the dock is shown: recovery, app-config, then the lists (phase-1.md 3.1, C6)."""
        folder = self.session.settings.value("download_folder")
        events = cloud_copies.recover(self.copies, folder, self.session.host_set.name)
        cloud_latest.recover(self.copies, self.downloads.lock_for)  # a copy a crash left writable (4.3)
        self._say(*[say(S.SET_ASIDE, os.path.basename(path)) for kind, path in events if kind == cloud_copies.SET_ASIDE])
        self.session.config.fetch(self._runner, self._transport, lambda _cfg: self.refresh_all())

    # --- signing in ----------------------------------------------------------------------------

    def _say(self, *sentences):
        self._messages = [s for s in sentences if s]
        self.render()

    def _failure(self, outcome):
        if outcome.message == cloud_session.NOT_OFFERED:
            return say(S.SIGN_IN_NOT_OFFERED)
        if outcome.kind == cloud_session.UNREACHABLE or outcome.message in (net.OFFLINE, net.TIMEOUT):
            return say(S.CANNOT_REACH)
        if outcome.message == "busy":
            return say(S.BUSY)
        return say(S.SOMETHING_WENT_WRONG)

    def _continue(self):
        email = self.email_edit.text().strip()
        if not email or self._busy or self.session.seconds_until_next_code():
            return
        self._busy = True
        self._say()
        self._code_email = email
        self.session.request_code(email, self._code_requested)

    def _code_requested(self, outcome):
        self._busy = False
        self._timer.start()
        if outcome.kind == cloud_session.SENT:
            self._step = CODE_STEP
            self.code_edit.clear()
            self._say()
            self.code_edit.setFocus()
        elif outcome.kind == cloud_session.WAIT:
            self._say(say(S.WAIT_A_MINUTE) if outcome.message == cloud_session.RATE_LIMITED else None)
        else:
            self._say(self._failure(outcome))

    def _verify(self):
        code = self.code_edit.text().strip()
        if not code or self._busy or self._step != CODE_STEP:
            return
        self._busy = True
        self._say()
        self.session.verify(self._code_email, code, self._verified)

    def _verified(self, outcome):
        self._busy = False
        kind = outcome.kind
        if kind == cloud_session.SIGNED_IN:
            self._step = EMAIL_STEP
            self.code_edit.clear()
            self.lists.load()
            self._say(outcome.message)  # a licence note in the portal's words, if any; still signed in
            self.refresh_all()
        elif kind == cloud_session.NOT_VALID:
            self._say(say(S.CODE_NOT_VALID))
        elif kind == cloud_session.REFUSED:
            self._step = SPENT_STEP  # the code is spent: only Back remains
            self._say(outcome.message)  # the portal's own words, verbatim (D17)
        elif kind == cloud_session.STORE_REFUSED:
            self._step = SPENT_STEP
            self._say(say(S.NOT_KEPT))
        else:
            self._say(self._failure(outcome))

    def _back(self):
        if self._busy:
            return
        self._step = EMAIL_STEP
        self.code_edit.clear()
        self._say()

    # --- the lists ------------------------------------------------------------------------------

    def refresh_all(self):
        if not self.session.signed_in or self._busy:
            self.render()
            return
        self._busy = True
        self.render()
        self.lists.refresh_account(self._account_heard)

    def _account_heard(self, kind):
        self._busy = False
        if kind == cloud_lists.EXPIRED:
            self._expired()
            return
        self._refresh_projects()

    def _refresh_projects(self):
        self._projects_loading = True
        self.render()
        self.lists.refresh_projects(self._projects_heard)

    def _projects_heard(self, kind):
        self._projects_loading = False
        if kind == cloud_lists.EXPIRED:
            self._expired()
            return
        self.render()

    def _choose(self, org_id):
        self.lists.choose(org_id)
        self._refresh_projects()

    def _expired(self):
        self.lists.load()
        self._say(say(S.SESSION_EXPIRED))

    # --- signing out ------------------------------------------------------------------------------

    def _sign_out(self):
        if self._busy:
            return
        self.downloads.cancel_all()  # each removes its .part
        self._busy = True
        self.render()
        self.session.sign_out(self._signed_out)

    def _signed_out(self, outcome):
        self._busy = False
        self._step = EMAIL_STEP
        self.lists.load()
        failures = outcome.failures
        self._say(
            say(S.SIGNED_OUT_PLACE_KEPT) if cloud_session.PLACE_NOT_FREED in failures else None,
            say(S.SIGNED_OUT_SESSION_KEPT) if cloud_session.SESSION_NOT_ENDED in failures else None,
        )

    # --- copies -------------------------------------------------------------------------------------

    def _ask_for_folder(self):
        """Asked once; Documents/Mapit GIS Cloud by default (plan 7.4). None if the person cancels."""
        default = os.path.join(os.path.expanduser("~"), "Documents", "Mapit GIS Cloud")
        try:
            os.makedirs(default, mode=0o700, exist_ok=True)
        except OSError:
            default = os.path.expanduser("~")
        chosen = QFileDialog.getExistingDirectory(self, say(S.CHOOSE_FOLDER), default)
        return chosen or None

    def _folder(self):
        folder = self.session.settings.value("download_folder")
        if folder and os.path.isdir(folder):
            return folder
        folder = self._choose_folder()
        if folder:
            self.session.settings.set_value("download_folder", folder)
        return folder

    def _download(self, project, org_id, again):
        if self._busy or project.id in self.downloads.running:
            return
        folder = self._folder()
        if not folder:
            return
        self._say()
        self.downloads.download(
            project, org_id, folder, lambda done, total: self._progress(project.id, done, total),
            lambda outcome: self._downloaded(project, outcome), again=again,
        )
        self.render()

    def _get_latest(self, project):
        """Only when pressed (D44): the newest copy of the project, brought up to date."""
        if self._busy or project.id in self.downloads.running:
            return
        self._say(say(S.GETTING_THE_LATEST))
        self.downloads.get_latest(project, lambda outcome: self._got_latest(project, outcome))
        self.render()

    def _got_latest(self, project, outcome):
        kind = outcome.kind
        lt = cloud_latest
        if kind == lt.LATEST:
            title = project.title
            removed = removed_sentence(outcome.removed)
            self._say(say(S.NOW_THE_LATEST_RELEASE, title, outcome.code) if outcome.code else say(S.NOW_THE_LATEST, title),
                      removed)
            if removed:
                self._notify(removed)
        elif kind == lt.CURRENT:
            self._say(say(S.ALREADY_LATEST))
        elif kind == lt.LOCAL_CHANGES:
            self._say(say(S.LOCAL_CHANGES_KEPT))
        elif kind == lt.NOT_PULLABLE:
            self._say(say(S.DOWNLOAD_AGAIN_INSTEAD))
        elif kind == lt.COPY_IN_USE:
            self._say(say(S.COPY_IN_USE))
        elif kind == lt.FAILED:
            self._say(say(S.SOMETHING_WENT_WRONG))
        elif kind in (lt.NO_COPY, lt.CANCELLED):
            self._say()
        else:  # the endings a download shares: refused, service, unreachable, expired, cancelled, busy
            self._downloaded(project, outcome)

    def _notify(self, sentence):
        """A note in QGIS's message bar as well as the dock, since the map itself changed.

        The bar renders rich text and the sentence carries layer names from the project, so it
        is escaped: a name is shown as written, never as markup.
        """
        try:
            from qgis.core import Qgis
            from qgis.utils import iface
        except ImportError:
            return
        if iface is not None:
            iface.messageBar().pushMessage(
                say(S.DOCK_TITLE), html.escape(sentence, quote=False), Qgis.MessageLevel.Info, 10
            )

    def _progress(self, project_id, done, total):
        bar = self._bars.get(project_id)
        if bar is not None and total:
            bar.setRange(0, 1000)
            bar.setValue(int(done * 1000 / total))

    def _cancel(self, project_id):
        job = self.downloads.running.get(project_id)
        if job is not None:
            job.cancel()

    def _open(self, copy, project):
        # The check (phase-3.md D6, D7): a damaged copy still reads, so it is shown, and the
        # panel says it can no longer be brought up to date. Read only, about a millisecond.
        damaged = cloud_copies.check_file(copy.path)
        cloud_download.add_layers(copy.path, cloud_copies.layer_names(copy.path), project.title)
        if damaged:
            self._say(say(S.COPY_DAMAGED, project.title))

    def _downloaded(self, project, outcome):
        kind = outcome.kind
        dl = cloud_download
        if kind == dl.KEPT:
            self._say(
                say(S.KEPT_TO_VIEW, project.title),
                say(S.OLD_COPY_KEPT, os.path.basename(outcome.kept_old)) if outcome.kept_old else None,
            )
        elif kind == dl.CURRENT:
            self._say(say(S.ALREADY_LATEST))
        elif kind == dl.REFUSED:
            self._say(outcome.message)  # the portal's own words; still signed in
        elif kind == dl.SERVICE:
            self._say(self._service_words(outcome))
        elif kind == dl.INCOMPLETE:
            self._say(say(S.DOWNLOAD_INCOMPLETE))
        elif kind == dl.NOT_A_COPY:
            self._say(say(S.NOT_THIS_PROJECT))
        elif kind == dl.WRITE_FAILED:
            self._say(say(S.NOT_SAVED, outcome.path or ""))
        elif kind == dl.UNREACHABLE:
            self._say(say(S.CANNOT_REACH))
        elif kind == dl.EXPIRED:
            self._expired()
        else:  # cancelled, busy
            self.render()

    def _service_words(self, outcome):
        code = outcome.code
        if code in _SERVICE_OWN_WORDS and outcome.message:
            return outcome.message  # the service's own words; still signed in, nothing on this computer lost
        return say({
            "qgis_writes_off": S.QGIS_WRITES_OFF,
            "licence_required": S.LICENCE_REQUIRED,
            "forbidden": S.NO_DOWNLOAD_ROLE,
            "organisation_not_active": S.ORGANISATION_NOT_ACTIVE,
            "not_found": S.PROJECT_GONE,
            "project_deleted": S.PROJECT_DELETED,
            "lease_held": S.PROJECT_BUSY,
            "internal": S.PROJECT_BUSY,
        }.get(code, S.SOMETHING_WENT_WRONG))
