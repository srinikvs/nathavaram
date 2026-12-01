"""Sidebar navigation model. One place decides what each role sees.

Real routes keep their own server-side role checks; hiding a link here is only
a convenience, never the access control.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.permissions import (
    can_review_deleted,
    can_upload_staged_import,
    is_admin,
    needs_voter_approval,
)

ALL = "all"
MANAGER = "manager"  # manager or admin
ADMIN = "admin"
USER = "user"  # regular user only (not manager/admin)
STAGED_IMPORT = "staged_import"  # any role that may upload staged imports


@dataclass(frozen=True)
class NavItem:
    label: str
    path: str
    audience: str = ALL
    coming_soon: bool = False
    is_logout: bool = False
    badge_key: str | None = None
    is_heading: bool = False  # Non-clickable sub-heading (Approvals under Admin).


@dataclass(frozen=True)
class NavSection:
    title: str
    items: tuple[NavItem, ...]


def _soon(label: str, path: str, audience: str = ALL) -> NavItem:
    return NavItem(label, path, audience, coming_soon=True)


def _heading(label: str, audience: str = ALL) -> NavItem:
    return NavItem(label, "", audience, is_heading=True)


NAV_SECTIONS: tuple[NavSection, ...] = (
    NavSection("Overview", (_soon("Dashboard", "/dashboard"),)),
    NavSection(
        "Voters",
        (
            NavItem("Voters List", "/voters"),
            NavItem("My requests", "/my-requests", USER),
            NavItem("Deleted voters", "/voters/deleted", MANAGER),
            _soon("Generate Slips", "/slips"),
            NavItem("Reports", "/reports"),
        ),
    ),
    NavSection(
        "Campaign",
        (
            NavItem("SMS", "/campaign/sms"),
            NavItem("WhatsApp", "/campaign/whatsapp"),
            _soon("Voice Calls", "/campaign/voice-calls"),
            _soon("Projection", "/campaign/projection"),
            _soon("Activities", "/campaign/activities"),
            NavItem("Public Issues", "/issues"),
        ),
    ),
    NavSection(
        "Admin",
        (
            # Approvals stays under Admin; sub-heading groups review vs tools.
            _heading("Review", MANAGER),
            NavItem("Approvals", "/approvals", MANAGER, badge_key="pending_approvals"),
            NavItem("Imports", "/imports", STAGED_IMPORT),
            _heading("Tools", ADMIN),
            NavItem("Master Data", "/master-data", ADMIN),
            _soon("Survey Report", "/survey-report", ADMIN),
            NavItem("Import CSV / Excel", "/imports/new", STAGED_IMPORT),
            NavItem("Users", "/users", ADMIN),
            NavItem("Change password", "/change-password"),
            NavItem("Log out", "/logout", is_logout=True),
        ),
    ),
)

COMING_SOON_PAGES: dict[str, NavItem] = {
    item.path: item for section in NAV_SECTIONS for item in section.items if item.coming_soon
}


def can_see(user, item: NavItem) -> bool:
    if item.audience == ALL:
        return True
    if item.audience == USER:
        return needs_voter_approval(user)
    if item.audience == MANAGER:
        return can_review_deleted(user)
    if item.audience == STAGED_IMPORT:
        return can_upload_staged_import(user)
    return is_admin(user)


def active_path(current_path: str) -> str | None:
    """Href of the nav item that owns ``current_path``: exact match or a subpath
    (``/voters/12/edit`` -> ``/voters``). The longest matching href wins, so a more
    specific item beats a shorter prefix, and unrelated routes match nothing."""
    best: str | None = None
    for section in NAV_SECTIONS:
        for item in section.items:
            if item.is_logout or item.is_heading or item.path == "/" or not item.path:
                continue
            owns = current_path == item.path or current_path.startswith(item.path + "/")
            if owns and (best is None or len(item.path) > len(best)):
                best = item.path
    return best


def sections_for(user) -> list[NavSection]:
    """Sections visible to this user, with empty sections dropped."""
    if user is None:
        return []
    visible = []
    for section in NAV_SECTIONS:
        items = tuple(item for item in section.items if can_see(user, item))
        if items:
            visible.append(NavSection(section.title, items))
    return visible
