"""Mirror of the extensions (and their sources) installed in Suwayomi.

Rows are never deleted: anything no longer installed in Suwayomi is only
flagged inactive, so its history survives an uninstall and comes back on
the same row if the extension is reinstalled.
"""

from datetime import datetime, timezone
from typing import Callable, Optional

from sqlmodel import Session, select

from app.models import SuwayomiExtension, SuwayomiSource
from app.services import suwayomi_client
from app.services.suwayomi_client import SuwayomiExtensionInfo, SuwayomiUnavailable

ProgressCallback = Callable[[int, int], None]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def apply_extensions(session: Session, installed: list[SuwayomiExtensionInfo], now: Optional[datetime] = None) -> dict:
    """Upsert `installed` into the DB and deactivate what's missing from it.
    Returns counters for the jobs page."""
    now = now or _now()
    counts = {"active": 0, "added": 0, "reactivated": 0, "deactivated": 0, "sources": 0}

    existing_ext = {e.pkg_name: e for e in session.exec(select(SuwayomiExtension)).all()}
    existing_src = {s.source_id: s for s in session.exec(select(SuwayomiSource)).all()}
    seen_ext: set[str] = set()
    seen_src: set[str] = set()

    for info in installed:
        seen_ext.add(info.pkg_name)
        ext = existing_ext.get(info.pkg_name)
        if ext is None:
            ext = SuwayomiExtension(pkg_name=info.pkg_name, first_seen_at=now)
            existing_ext[info.pkg_name] = ext
            counts["added"] += 1
        elif not ext.is_active:
            counts["reactivated"] += 1
        ext.name = info.name
        ext.lang = info.lang
        ext.version_name = info.version_name
        ext.version_code = info.version_code
        ext.is_nsfw = info.is_nsfw
        ext.is_obsolete = info.is_obsolete
        ext.has_update = info.has_update
        ext.icon_url = info.icon_url
        ext.is_active = True
        ext.deactivated_at = None
        ext.last_seen_at = now
        ext.updated_at = now
        session.add(ext)
        counts["active"] += 1

        for src_info in info.sources:
            seen_src.add(src_info.id)
            src = existing_src.get(src_info.id)
            if src is None:
                src = SuwayomiSource(source_id=src_info.id, extension_pkg_name=info.pkg_name, first_seen_at=now)
                existing_src[src_info.id] = src
            src.extension_pkg_name = info.pkg_name
            src.name = src_info.name
            src.display_name = src_info.display_name
            src.lang = src_info.lang
            src.is_nsfw = src_info.is_nsfw
            src.is_active = True
            src.deactivated_at = None
            src.last_seen_at = now
            src.updated_at = now
            session.add(src)
            counts["sources"] += 1

    for pkg_name, ext in existing_ext.items():
        if pkg_name not in seen_ext and ext.is_active:
            ext.is_active = False
            ext.deactivated_at = now
            ext.updated_at = now
            session.add(ext)
            counts["deactivated"] += 1
    for source_id, src in existing_src.items():
        if source_id not in seen_src and src.is_active:
            src.is_active = False
            src.deactivated_at = now
            src.updated_at = now
            session.add(src)

    session.commit()
    return counts


def sync_suwayomi_extensions(session: Session, progress_callback: Optional[ProgressCallback] = None) -> dict:
    installed = suwayomi_client.fetch_installed_extensions()
    if not installed:
        has_active = session.exec(select(SuwayomiExtension).where(SuwayomiExtension.is_active == True)).first()  # noqa: E712
        if has_active is not None:
            # An empty answer is far more likely a Suwayomi hiccup (still
            # starting, extensions not loaded yet) than the user having
            # uninstalled everything -- don't flag the whole list inactive.
            raise SuwayomiUnavailable("Suwayomi n'a renvoyé aucune extension installée : liste conservée telle quelle")
    if progress_callback:
        progress_callback(0, len(installed))
    counts = apply_extensions(session, installed)
    if progress_callback:
        progress_callback(len(installed), len(installed))
    return counts


LOCAL_SOURCE_ID = "0"


def resolve_source(session: Session, source_id: Optional[str]) -> tuple[Optional[SuwayomiSource], Optional[SuwayomiExtension]]:
    """The stored source and its extension for a manga's suwayomi_source_id
    (either may be None if the extensions list hasn't seen it yet)."""
    if not source_id:
        return None, None
    source = session.exec(select(SuwayomiSource).where(SuwayomiSource.source_id == source_id)).first()
    if source is None:
        return None, None
    extension = session.exec(
        select(SuwayomiExtension).where(SuwayomiExtension.pkg_name == source.extension_pkg_name)
    ).first()
    return source, extension
