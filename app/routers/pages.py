import shutil
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

import httpx
from fastapi import APIRouter, Depends, Request, UploadFile, File, Form
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, or_
from sqlmodel import Session, select

from app.config import settings
from app.database import get_session
from app.models import (
    Category,
    ChapterSource,
    Manga,
    ReadingUnit,
    ScheduledJob,
    Status,
    SuwayomiCategory,
    SuwayomiExtension,
    SuwayomiSource,
    SyncLog,
    SyncSource,
    SyncStatus,
)
from app.services import jobs, scheduler
from app.services import anilist_client, komga_client, library_client, mangadex_client, mangaupdates_client
from app.services import suwayomi_client
from app.services.excel_importer import import_excel
from app.services import suwayomi_files
from app.services.suwayomi_extensions import LOCAL_SOURCE_ID, resolve_source
from app.services.sync_service import (
    apply_identify,
    apply_mangaupdates_counts,
    enrich_with_anilist,
    link_manga_to_komga_series,
    search_identify_candidates,
    set_reading_unit,
    sync_komga_library,
    sync_manga_all_sources,
    sync_manga_with_komga,
    sync_manga_with_anilist_link,
    sync_manga_with_mangadex,
    sync_manga_with_mangaupdates,
    sync_server_folders,
    sync_suwayomi_library,
)

router = APIRouter()
templates = Jinja2Templates(directory="app/templates")
# Cache-busts /static/* URLs on every process start so a fresh Docker image
# (new CSS/JS) doesn't get served from a browser's stale cache of the old
# files at the same path -- Unraid restarts the container on every update.
templates.env.globals["static_version"] = str(int(time.time()))

# Suwayomi categories are freeform user-created labels (not a fixed enum
# like Status), so their tag color is derived deterministically from the
# name itself -- the same category always gets the same color, without a
# hardcoded name->color map that would break on a category we've never seen.
_TAG_PALETTE = ["tag-blue", "tag-teal", "tag-purple", "tag-amber", "tag-pink", "tag-green"]


def _tag_color(name: str) -> str:
    return _TAG_PALETTE[sum(ord(c) for c in name) % len(_TAG_PALETTE)]


templates.env.filters["tag_color"] = _tag_color

# Progress of the bulk background jobs lives in app/services/jobs.py, shared
# with the scheduler so a manual and a scheduled run can't overlap and both
# show up the same way in the UI.
_full_sync_progress = jobs.state("manga_sources_sync")
_suwayomi_sync_progress = jobs.state("suwayomi_sync")
_komga_sync_progress = jobs.state("komga_sync")
_library_sync_progress = jobs.state("library_sync")


def _localtime(value: Optional[datetime], fmt: str = "%d/%m/%Y %H:%M") -> str:
    if value is None:
        return "—"
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    try:
        tz = ZoneInfo(settings.display_timezone)
    except Exception:  # noqa: BLE001 -- unknown/missing tz data: fall back to UTC
        tz = timezone.utc
    return value.astimezone(tz).strftime(fmt)


templates.env.filters["localtime"] = _localtime


def _filtered_mangas(
    session: Session,
    category: str,
    status: str,
    q: str,
    needs_manual_match: str,
    behind: str = "",
    suwayomi_category: str = "",
) -> list[Manga]:
    statement = select(Manga)
    if category:
        try:
            statement = statement.where(Manga.category == Category(category))
        except ValueError:
            pass
    if status:
        try:
            statement = statement.where(Manga.status == Status(status))
        except ValueError:
            pass
    if needs_manual_match == "true":
        statement = statement.where(Manga.needs_manual_match == True)  # noqa: E712
    mangas = session.exec(statement).all()
    if q:
        q_lower = q.lower()
        mangas = [m for m in mangas if q_lower in m.title_en.lower() or q_lower in m.server_folder.lower()]
    if behind == "true":
        # chapters_behind is a computed property, not a DB column -- filter in Python.
        mangas = [m for m in mangas if (m.chapters_behind or 0) > 0]
    if suwayomi_category:
        # Suwayomi categories are stored as a JSON list, not a DB column -- filter in Python.
        mangas = [m for m in mangas if suwayomi_category in m.suwayomi_categories]
    mangas.sort(key=lambda m: m.title_en.lower())
    return mangas


def _distinct_suwayomi_categories(session: Session) -> list[str]:
    """Suwayomi categories in Suwayomi's own order (as stored by the last
    Suwayomi sync), followed by any category still found on a manga but not
    in that list (e.g. before the first sync after an upgrade), A-Z."""
    ordered = [
        c.name for c in session.exec(select(SuwayomiCategory).order_by(SuwayomiCategory.position)).all()
    ]
    names: set[str] = set()
    for manga in session.exec(select(Manga)).all():
        names.update(manga.suwayomi_categories)
    return ordered + sorted(names - set(ordered))


def _compute_stats(session: Session, suwayomi_categories: list[str]) -> dict:
    all_mangas = session.exec(select(Manga)).all()
    return {
        "total": len(all_mangas),
        "by_category": [
            (name, sum(1 for m in all_mangas if name in m.suwayomi_categories)) for name in suwayomi_categories
        ],
        "by_status": [(s.value, sum(1 for m in all_mangas if m.status == s)) for s in Status],
    }


@router.get("/", response_class=HTMLResponse)
def dashboard(
    request: Request,
    category: str = "",
    status: str = "",
    q: str = "",
    needs_manual_match: str = "",
    behind: str = "",
    suwayomi_category: str = "",
    session: Session = Depends(get_session),
):
    mangas = _filtered_mangas(session, category, status, q, needs_manual_match, behind, suwayomi_category)
    suwayomi_categories = _distinct_suwayomi_categories(session)
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "mangas": mangas,
            "stats": _compute_stats(session, suwayomi_categories),
            "filters": {
                "category": category,
                "status": status,
                "q": q,
                "needs_manual_match": needs_manual_match,
                "behind": behind,
                "suwayomi_category": suwayomi_category,
            },
            "statuses": [s.value for s in Status],
            "suwayomi_categories": suwayomi_categories,
            "flash": request.query_params.get("flash"),
            "progress": _full_sync_progress,
            "suwayomi_progress": _suwayomi_sync_progress,
        },
    )


@router.get("/partials/mangas-table", response_class=HTMLResponse)
def mangas_table_partial(
    request: Request,
    category: str = "",
    status: str = "",
    q: str = "",
    needs_manual_match: str = "",
    behind: str = "",
    suwayomi_category: str = "",
    session: Session = Depends(get_session),
):
    mangas = _filtered_mangas(session, category, status, q, needs_manual_match, behind, suwayomi_category)
    return templates.TemplateResponse(request, "_mangas_table.html", {"mangas": mangas})


@router.get("/manga/{manga_id}", response_class=HTMLResponse)
def manga_detail(request: Request, manga_id: int, session: Session = Depends(get_session)):
    manga = session.get(Manga, manga_id)
    if manga is None:
        return HTMLResponse("Manga introuvable", status_code=404)
    folder_options = library_client.list_folders(manga.category)
    suwayomi_source, suwayomi_extension = resolve_source(session, manga.suwayomi_source_id)
    return templates.TemplateResponse(
        request,
        "detail.html",
        {
            "manga": manga,
            "suwayomi_source": suwayomi_source,
            "suwayomi_extension": suwayomi_extension,
            "local_source_id": LOCAL_SOURCE_ID,
            "library_mounted": library_client.is_mounted(),
            "library_root": str(settings.library_root),
            "folder_options": folder_options,
            "folder_prefix": library_client.CATEGORY_DIR_NAMES[manga.category],
            "suggested_folder": (
                library_client.suggest_folder(manga.title_en, manga.category, folders=folder_options)
                if folder_options and manga.server_folder not in folder_options
                else None
            ),
            "komga_web_url": (
                komga_client.series_web_url(manga.komga_series_id) if manga.komga_series_id else None
            ),
            "suwayomi_web_url": (
                suwayomi_client.manga_web_url(manga.suwayomi_manga_id) if manga.suwayomi_manga_id else None
            ),
        },
    )


@router.post("/manga/{manga_id}/sync")
def manga_sync(manga_id: int, session: Session = Depends(get_session)):
    manga = session.get(Manga, manga_id)
    if manga is not None:
        sync_manga_all_sources(session, manga)
    return RedirectResponse(f"/manga/{manga_id}", status_code=303)


@router.post("/manga/{manga_id}/mangaupdates-url")
def manga_set_mangaupdates_url(
    manga_id: int, mangaupdates_url: str = Form(...), session: Session = Depends(get_session)
):
    manga = session.get(Manga, manga_id)
    if manga is not None and mangaupdates_url.strip():
        manga.mangaupdates_url = mangaupdates_url.strip()
        manga.needs_manual_match = False
        manga.match_candidates = []
        manga.sync_error = None
        session.add(manga)
        session.commit()
        # Sync immediately off the new link so the corrected data shows up
        # right away instead of waiting for the next scheduled/manual sync.
        sync_manga_with_mangaupdates(session, manga)
        enrich_with_anilist(session, manga)
        _push_mangaupdates_link_to_komga(session, manga)
    return RedirectResponse(f"/manga/{manga_id}#mangaupdates", status_code=303)


def _push_mangaupdates_link_to_komga(session: Session, manga: Manga) -> None:
    """A MangaUpdates link corrected here must reach Komga right away --
    otherwise Komga keeps the old one until the next full Komga sync."""
    if settings.komga_url and manga.komga_series_id:
        sync_manga_with_komga(session, manga)


@router.post("/manga/{manga_id}/komga-series")
def manga_set_komga_series(manga_id: int, komga_series: str = Form(""), session: Session = Depends(get_session)):
    manga = session.get(Manga, manga_id)
    if manga is not None:
        error = link_manga_to_komga_series(session, manga, komga_series)
        if error:
            manga.komga_sync_error = error
            session.add(manga)
            session.commit()
    return RedirectResponse(f"/manga/{manga_id}#komga", status_code=303)


@router.post("/manga/{manga_id}/komga-sync")
def manga_komga_sync(manga_id: int, session: Session = Depends(get_session)):
    manga = session.get(Manga, manga_id)
    if manga is not None:
        sync_manga_with_komga(session, manga)
    return RedirectResponse(f"/manga/{manga_id}#komga", status_code=303)


@router.post("/manga/{manga_id}/server-folder")
def manga_set_server_folder(
    manga_id: int, server_folder: str = Form(...), session: Session = Depends(get_session)
):
    manga = session.get(Manga, manga_id)
    if manga is not None and server_folder.strip():
        manga.server_folder = server_folder.strip()
        manga.updated_at = datetime.now(timezone.utc)
        session.add(manga)
        session.commit()
    return RedirectResponse(f"/manga/{manga_id}#suwayomi", status_code=303)


@router.post("/manga/{manga_id}/category")
def manga_set_category(manga_id: int, category: str = Form(...), session: Session = Depends(get_session)):
    manga = session.get(Manga, manga_id)
    if manga is not None:
        try:
            manga.category = Category(category)
            manga.updated_at = datetime.now(timezone.utc)
            session.add(manga)
            session.commit()
        except ValueError:
            pass
    return RedirectResponse(f"/manga/{manga_id}#suwayomi", status_code=303)


@router.post("/manga/{manga_id}/manual-match")
def manga_manual_match(
    manga_id: int,
    series_id: Optional[int] = Form(None),
    series_id_custom: Optional[int] = Form(None),
    session: Session = Depends(get_session),
):
    manga = session.get(Manga, manga_id)
    chosen_id = series_id_custom or series_id
    if manga is not None and chosen_id:
        series = mangaupdates_client.fetch_series(chosen_id)
        manga.mangaupdates_id = series.series_id
        manga.mangaupdates_url = series.url
        manga.needs_manual_match = False
        manga.match_candidates = []
        manga.status_raw = series.status_raw
        apply_mangaupdates_counts(manga, series)
        manga.author = ", ".join(series.authors) or manga.author
        manga.artist = ", ".join(series.artists) or manga.artist
        manga.genres = series.genres or manga.genres
        manga.alt_titles = series.associated_titles or manga.alt_titles
        manga.cover_url = series.cover_url or manga.cover_url
        manga.description = series.description or manga.description
        manga.sync_error = None
        manga.last_synced_at = datetime.now(timezone.utc)
        manga.updated_at = datetime.now(timezone.utc)
        session.add(manga)
        session.commit()
        _push_mangaupdates_link_to_komga(session, manga)
    return RedirectResponse(f"/manga/{manga_id}#mangaupdates", status_code=303)


@router.post("/manga/{manga_id}/anilist-url")
def manga_set_anilist_url(manga_id: int, anilist_url: str = Form(...), session: Session = Depends(get_session)):
    manga = session.get(Manga, manga_id)
    if manga is not None and anilist_url.strip():
        manga.anilist_url = anilist_url.strip()
        manga.anilist_needs_manual_match = False
        manga.anilist_match_candidates = []
        session.add(manga)
        session.commit()
        sync_manga_with_anilist_link(session, manga)
    return RedirectResponse(f"/manga/{manga_id}#mangaupdates", status_code=303)


@router.post("/manga/{manga_id}/anilist-manual-match")
def manga_anilist_manual_match(manga_id: int, anilist_id: int = Form(...), session: Session = Depends(get_session)):
    manga = session.get(Manga, manga_id)
    if manga is not None:
        media = anilist_client.fetch_media_by_id(anilist_id)
        if media is not None:
            manga.anilist_id = media.id
            manga.anilist_url = media.url
            manga.anilist_latest_chapter = media.chapters
            manga.anilist_needs_manual_match = False
            manga.anilist_match_candidates = []
            manga.updated_at = datetime.now(timezone.utc)
            session.add(manga)
            session.commit()
    return RedirectResponse(f"/manga/{manga_id}#mangaupdates", status_code=303)


@router.post("/manga/{manga_id}/mangadex-url")
def manga_set_mangadex_url(manga_id: int, mangadex_url: str = Form(...), session: Session = Depends(get_session)):
    manga = session.get(Manga, manga_id)
    if manga is not None and mangadex_url.strip():
        manga.mangadex_url = mangadex_url.strip()
        manga.mangadex_needs_manual_match = False
        manga.mangadex_match_candidates = []
        session.add(manga)
        session.commit()
        sync_manga_with_mangadex(session, manga)
    return RedirectResponse(f"/manga/{manga_id}#mangaupdates", status_code=303)


@router.post("/manga/{manga_id}/mangadex-manual-match")
def manga_mangadex_manual_match(manga_id: int, mangadex_id: str = Form(...), session: Session = Depends(get_session)):
    manga = session.get(Manga, manga_id)
    if manga is not None and mangadex_id.strip():
        result = mangadex_client.fetch_manga(mangadex_id.strip())
        manga.mangadex_id = result.id
        manga.mangadex_url = result.url
        manga.mangadex_latest_chapter = result.latest_chapter
        manga.mangadex_needs_manual_match = False
        manga.mangadex_match_candidates = []
        manga.updated_at = datetime.now(timezone.utc)
        session.add(manga)
        session.commit()
    return RedirectResponse(f"/manga/{manga_id}#mangaupdates", status_code=303)


@router.post("/manga/{manga_id}/identify/search", response_class=HTMLResponse)
def manga_identify_search(
    request: Request, manga_id: int, title: str = Form(...), session: Session = Depends(get_session)
):
    manga = session.get(Manga, manga_id)
    if manga is None:
        return HTMLResponse("Manga introuvable", status_code=404)
    candidates = search_identify_candidates(title) if title.strip() else []
    return templates.TemplateResponse(
        request, "_identify_results.html", {"manga": manga, "query": title, "candidates": candidates}
    )


@router.post("/manga/{manga_id}/identify/confirm", response_class=HTMLResponse)
def manga_identify_confirm(
    request: Request, manga_id: int, candidate: str = Form(...), session: Session = Depends(get_session)
):
    manga = session.get(Manga, manga_id)
    if manga is None:
        return HTMLResponse("Manga introuvable", status_code=404)
    source, _, external_id = candidate.partition(":")
    if source not in {"mangaupdates", "mangadex", "anilist"} or not external_id:
        return HTMLResponse("Sélection invalide", status_code=400)
    result = apply_identify(session, manga, source, external_id)
    return templates.TemplateResponse(request, "_identify_confirm.html", {"result": result})


@router.post("/manga/{manga_id}/preferred-chapter-source")
def manga_set_preferred_chapter_source(
    manga_id: int, source: str = Form(...), session: Session = Depends(get_session)
):
    manga = session.get(Manga, manga_id)
    valid_sources = {s.value for s in ChapterSource}
    if manga is not None and source in valid_sources:
        manga.preferred_chapter_source = ChapterSource(source)
        manga.updated_at = datetime.now(timezone.utc)
        session.add(manga)
        session.commit()
    return RedirectResponse(f"/manga/{manga_id}#mangaupdates", status_code=303)


@router.post("/manga/{manga_id}/reading-unit")
def manga_set_reading_unit(manga_id: int, unit: str = Form(...), session: Session = Depends(get_session)):
    """"auto" hands the unit back to the detection (next Komga sync); a
    unit chosen by hand is pinned so the detection never overrides it."""
    manga = session.get(Manga, manga_id)
    if manga is not None:
        if unit == "auto":
            manga.reading_unit = None
            manga.reading_unit_pinned = False
            manga.reading_unit_detected_by = None
        elif unit in {u.value for u in ReadingUnit}:
            set_reading_unit(manga, ReadingUnit(unit), pinned=True)
        manga.updated_at = datetime.now(timezone.utc)
        session.add(manga)
        session.commit()
    return RedirectResponse(f"/manga/{manga_id}#suwayomi", status_code=303)


@router.post("/sync-all")
def sync_all():
    if not jobs.start_in_background("manga_sources_sync"):
        return RedirectResponse("/?flash=Une+synchronisation+est+déjà+en+cours...", status_code=303)
    return RedirectResponse("/?flash=Synchronisation+lancée+en+arrière-plan...", status_code=303)


@router.get("/partials/sync-progress", response_class=HTMLResponse)
def sync_progress(request: Request):
    return templates.TemplateResponse(request, "_sync_progress.html", {"progress": _full_sync_progress})


@router.post("/suwayomi/sync")
def suwayomi_sync():
    if not jobs.start_in_background("suwayomi_sync"):
        return RedirectResponse("/suwayomi?flash=Une+synchronisation+Suwayomi+est+déjà+en+cours...", status_code=303)
    return RedirectResponse("/suwayomi?flash=Synchronisation+Suwayomi+lancée+en+arrière-plan...", status_code=303)


@router.get("/partials/suwayomi-sync-progress", response_class=HTMLResponse)
def suwayomi_sync_progress_partial(request: Request):
    return templates.TemplateResponse(request, "_suwayomi_progress.html", {"progress": _suwayomi_sync_progress})


@router.get("/suwayomi", response_class=HTMLResponse)
def suwayomi_page(request: Request, session: Session = Depends(get_session)):
    pending = session.exec(
        select(Manga).where(Manga.suwayomi_review_pending == True).order_by(Manga.created_at.desc())  # noqa: E712
    ).all()
    unresolved = session.exec(
        select(Manga)
        .where(Manga.mangaupdates_url == "")
        .where(or_(Manga.suwayomi_review_pending == None, Manga.suwayomi_review_pending == False))  # noqa: E711,E712
        .order_by(Manga.created_at.desc())
        .limit(50)
    ).all()
    extensions = {m.id: resolve_source(session, m.suwayomi_source_id)[1] for m in pending}
    return templates.TemplateResponse(
        request,
        "suwayomi.html",
        {
            "pending": pending,
            "extensions": extensions,
            "local_source_id": LOCAL_SOURCE_ID,
            "unresolved": unresolved,
            "downloads": suwayomi_files.download_overview(session),
            "downloads_available": suwayomi_files.is_available(),
            "downloads_root": suwayomi_files.downloads_root(),
            "filing_progress": jobs.state("suwayomi_files"),
            "progress": _suwayomi_sync_progress,
            "flash": request.query_params.get("flash"),
        },
    )


@router.post("/suwayomi/review/{manga_id}")
def suwayomi_review(
    manga_id: int,
    category: str = Form(...),
    unit: str = Form(...),
    folder: str = Form(""),
    session: Session = Depends(get_session),
):
    """Confirms the category, reading unit and library folder of a manga
    freshly imported from Suwayomi, taking it off the "À valider" list, then
    files its already downloaded CBZ into that folder in the background. A
    unit that differs from the detected one (or replaces "not detected") is
    pinned so the automatic detection never overrides it."""
    manga = session.get(Manga, manga_id)
    if manga is None:
        return RedirectResponse("/suwayomi", status_code=303)
    try:
        new_category = Category(category)
    except ValueError:
        return RedirectResponse("/suwayomi?flash=Catégorie+inconnue.", status_code=303)
    folder = folder.strip().strip("/\\")
    if new_category != manga.category and (not folder or folder == manga.server_folder):
        # The suggested folder was picked for the old category.
        folder = library_client.suggest_folder(manga.title_en, new_category) or manga.title_en
    manga.category = new_category
    if folder and "/" not in folder and "\\" not in folder and folder not in {".", ".."}:
        manga.server_folder = folder
    if unit in {u.value for u in ReadingUnit} and (manga.reading_unit is None or ReadingUnit(unit) != manga.reading_unit):
        set_reading_unit(manga, ReadingUnit(unit), pinned=True)
    manga.suwayomi_review_pending = False
    manga.updated_at = datetime.now(timezone.utc)
    session.add(manga)
    session.commit()
    flash = f"{manga.title_en} validé."
    if suwayomi_files.is_available():
        jobs.start_manga_filing(manga.id)
        flash += " Rangement des CBZ lancé en arrière-plan (résultat dans l'Historique)."
    else:
        flash += " Rangement des CBZ impossible : dossier de téléchargements Suwayomi introuvable."
    return RedirectResponse(f"/suwayomi?{urlencode({'flash': flash})}", status_code=303)


@router.post("/suwayomi/files/run")
def suwayomi_files_run():
    if not suwayomi_files.is_available():
        return RedirectResponse("/suwayomi?flash=Dossier+de+téléchargements+Suwayomi+introuvable.", status_code=303)
    if not jobs.start_in_background("suwayomi_files"):
        return RedirectResponse("/suwayomi?flash=Un+rangement+est+déjà+en+cours...", status_code=303)
    return RedirectResponse("/suwayomi?flash=Rangement+lancé+en+arrière-plan+(résultat+dans+l'Historique).", status_code=303)


@router.post("/suwayomi/files/simulate")
def suwayomi_files_simulate():
    if not suwayomi_files.is_available():
        return RedirectResponse("/suwayomi?flash=Dossier+de+téléchargements+Suwayomi+introuvable.", status_code=303)
    jobs.start_filing_simulation()
    return RedirectResponse(
        "/suwayomi?flash=Simulation+lancée+:+aucun+fichier+ne+sera+touché,+le+plan+apparaît+dans+l'Historique.",
        status_code=303,
    )


@router.get("/suwayomi/extensions", response_class=HTMLResponse)
def suwayomi_extensions_page(request: Request, session: Session = Depends(get_session)):
    extensions = session.exec(
        select(SuwayomiExtension).order_by(SuwayomiExtension.is_active.desc(), func.lower(SuwayomiExtension.name))
    ).all()
    sources_by_pkg: dict[str, list[SuwayomiSource]] = {}
    for src in session.exec(select(SuwayomiSource).order_by(SuwayomiSource.is_active.desc(), SuwayomiSource.name)).all():
        sources_by_pkg.setdefault(src.extension_pkg_name, []).append(src)
    manga_counts = dict(
        session.exec(
            select(Manga.suwayomi_source_id, func.count(Manga.id))
            .where(Manga.suwayomi_source_id != None)  # noqa: E711
            .group_by(Manga.suwayomi_source_id)
        ).all()
    )
    job = jobs.get("suwayomi_extensions_sync")
    return templates.TemplateResponse(
        request,
        "suwayomi_extensions.html",
        {
            "manga_counts": manga_counts,
            "extensions": extensions,
            "sources_by_pkg": sources_by_pkg,
            "active_count": sum(1 for e in extensions if e.is_active),
            "inactive_count": sum(1 for e in extensions if not e.is_active),
            "job": job,
            "record": session.get(ScheduledJob, job.id),
            "next_run": scheduler.next_run_time(job.id),
            "flash": request.query_params.get("flash"),
        },
    )


@router.post("/suwayomi/extensions/sync")
def suwayomi_extensions_sync():
    if not jobs.start_in_background("suwayomi_extensions_sync"):
        return RedirectResponse("/suwayomi/extensions?flash=Une+mise+à+jour+des+extensions+est+déjà+en+cours...", status_code=303)
    return RedirectResponse("/suwayomi/extensions?flash=Mise+à+jour+des+extensions+lancée+en+arrière-plan...", status_code=303)


@router.post("/komga/sync")
def komga_sync():
    if not jobs.start_in_background("komga_sync"):
        return RedirectResponse("/komga?flash=Une+synchronisation+Komga+est+déjà+en+cours...", status_code=303)
    return RedirectResponse("/komga?flash=Synchronisation+Komga+lancée+en+arrière-plan...", status_code=303)


@router.get("/partials/komga-sync-progress", response_class=HTMLResponse)
def komga_sync_progress_partial(request: Request):
    return templates.TemplateResponse(request, "_komga_progress.html", {"progress": _komga_sync_progress})


@router.get("/komga", response_class=HTMLResponse)
def komga_page(request: Request, session: Session = Depends(get_session)):
    unmatched_manga = session.exec(
        select(Manga).where(Manga.komga_series_id == None).order_by(Manga.title_en)  # noqa: E711
    ).all()
    return templates.TemplateResponse(
        request,
        "komga.html",
        {
            "komga_configured": bool(settings.komga_url),
            "unmatched_manga": unmatched_manga,
            "progress": _komga_sync_progress,
            "flash": request.query_params.get("flash"),
        },
    )


@router.get("/config", response_class=HTMLResponse)
def config_page(request: Request):
    return templates.TemplateResponse(request, "config.html", {})


@router.get("/import", response_class=HTMLResponse)
def import_page(request: Request):
    return templates.TemplateResponse(request, "import.html", {"summary": None})


@router.post("/import", response_class=HTMLResponse)
def import_post(request: Request, file: UploadFile = File(...), session: Session = Depends(get_session)):
    with tempfile.NamedTemporaryFile(suffix=".xlsx", delete=False) as tmp:
        shutil.copyfileobj(file.file, tmp)
        tmp_path = Path(tmp.name)
    try:
        summary = import_excel(tmp_path, session)
    finally:
        tmp_path.unlink(missing_ok=True)
    return templates.TemplateResponse(request, "import.html", {"summary": summary})


_LOG_SOURCE_LABELS = {
    "job": "⏱️ Tâche",
    "files": "📦 Rangement",
    "suwayomi": "Suwayomi",
    "komga": "Komga",
    "library": "Dossiers serveur",
    "mangaupdates": "MangaUpdates",
    "mangadex": "MangaDex",
    "anilist": "AniList",
    "excel": "Import Excel",
}
_LOG_STATUS_LABELS = {"success": "✅ Succès", "error": "❌ Erreur", "running": "⏳ En cours"}
_LOGS_PAGE_SIZE = 100


def _parse_day(value: str) -> Optional[datetime]:
    try:
        return datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return None


def _format_duration(seconds: Optional[float]) -> str:
    if seconds is None:
        return ""
    seconds = int(round(seconds))
    if seconds < 60:
        return f"{seconds} s"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{minutes} min {seconds:02d} s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours} h {minutes:02d} min"


templates.env.filters["duration"] = _format_duration


@router.get("/logs", response_class=HTMLResponse)
def logs(
    request: Request,
    source: str = "",
    status: str = "",
    job: str = "",
    trigger: str = "",
    date_from: str = "",
    date_to: str = "",
    q: str = "",
    page: int = 1,
    session: Session = Depends(get_session),
):
    query = select(SyncLog)
    if source in _LOG_SOURCE_LABELS:
        query = query.where(SyncLog.source == SyncSource(source))
    if status in _LOG_STATUS_LABELS:
        query = query.where(SyncLog.status == SyncStatus(status))
    if job in jobs.JOBS:
        query = query.where(SyncLog.job_id == job)
    if trigger in {"planifié", "manuel"}:
        query = query.where(SyncLog.trigger == trigger)
    # Dates are picked in the display timezone but stored in UTC.
    try:
        tz = ZoneInfo(settings.display_timezone)
    except Exception:  # noqa: BLE001
        tz = timezone.utc
    start = _parse_day(date_from)
    if start is not None:
        query = query.where(SyncLog.created_at >= start.replace(tzinfo=tz).astimezone(timezone.utc).replace(tzinfo=None))
    end = _parse_day(date_to)
    if end is not None:
        end = (end + timedelta(days=1)).replace(tzinfo=tz).astimezone(timezone.utc).replace(tzinfo=None)
        query = query.where(SyncLog.created_at < end)
    q = q.strip()
    if q:
        pattern = f"%{q}%"
        manga_ids = select(Manga.id).where(Manga.title_en.ilike(pattern))
        query = query.where(or_(SyncLog.message.ilike(pattern), SyncLog.manga_id.in_(manga_ids)))

    total = session.exec(select(func.count()).select_from(query.subquery())).one()
    pages = max((total + _LOGS_PAGE_SIZE - 1) // _LOGS_PAGE_SIZE, 1)
    page = min(max(page, 1), pages)
    entries = session.exec(
        query.order_by(SyncLog.created_at.desc(), SyncLog.id.desc())
        .offset((page - 1) * _LOGS_PAGE_SIZE)
        .limit(_LOGS_PAGE_SIZE)
    ).all()
    manga_ids_on_page = {e.manga_id for e in entries if e.manga_id}
    manga_titles = (
        dict(session.exec(select(Manga.id, Manga.title_en).where(Manga.id.in_(manga_ids_on_page))).all())
        if manga_ids_on_page
        else {}
    )
    filters = {
        "source": source,
        "status": status,
        "job": job,
        "trigger": trigger,
        "date_from": date_from,
        "date_to": date_to,
        "q": q,
    }
    return templates.TemplateResponse(
        request,
        "logs.html",
        {
            "logs": entries,
            "manga_titles": manga_titles,
            "filters": filters,
            "active_filters": any(filters.values()),
            "query_string": urlencode({k: v for k, v in filters.items() if v}),
            "source_labels": _LOG_SOURCE_LABELS,
            "status_labels": _LOG_STATUS_LABELS,
            "job_labels": {job_id: j.label for job_id, j in jobs.JOBS.items()},
            "total": total,
            "page": page,
            "pages": pages,
        },
    )


@router.get("/server-folders", response_class=HTMLResponse)
def server_folders_page(request: Request, session: Session = Depends(get_session)):
    mounted = library_client.is_mounted()
    rows = []
    if mounted:
        folders_by_category = {c: library_client.list_folders(c) for c in Category}
        mangas = session.exec(select(Manga)).all()
        for manga in sorted(mangas, key=lambda m: m.title_en.lower()):
            folders = folders_by_category[manga.category]
            current_valid = manga.server_folder in folders
            suggested_folder = (
                library_client.suggest_folder(manga.title_en, manga.category, folders=folders)
                if not current_valid
                else None
            )
            rows.append(
                {
                    "manga": manga,
                    "current_path": library_client.folder_display_path(manga.category, manga.server_folder),
                    "current_valid": current_valid,
                    "suggested_folder": suggested_folder,
                    "suggested_path": (
                        library_client.folder_display_path(manga.category, suggested_folder)
                        if suggested_folder
                        else None
                    ),
                }
            )
    return templates.TemplateResponse(
        request,
        "server_folders.html",
        {
            "mounted": mounted,
            "library_root": str(settings.library_root),
            "rows": rows,
            "sync_interval_label": jobs.interval_label(jobs.interval_minutes("library_sync", session)),
            "progress": _library_sync_progress,
            "flash": request.query_params.get("flash"),
        },
    )


@router.post("/server-folders/{manga_id}/apply")
def server_folders_apply(manga_id: int, folder: str = Form(...), session: Session = Depends(get_session)):
    manga = session.get(Manga, manga_id)
    if manga is not None and folder.strip():
        manga.server_folder = folder.strip()
        manga.updated_at = datetime.now(timezone.utc)
        session.add(manga)
        session.commit()
    return RedirectResponse("/server-folders?flash=Dossier+mis+à+jour", status_code=303)


@router.post("/server-folders/sync")
def server_folders_sync():
    if not jobs.start_in_background("library_sync"):
        return RedirectResponse("/server-folders?flash=Une+synchronisation+est+déjà+en+cours...", status_code=303)
    return RedirectResponse(
        "/server-folders?flash=Synchronisation+des+dossiers+lancée+en+arrière-plan...", status_code=303
    )


@router.get("/partials/server-folders-sync-progress", response_class=HTMLResponse)
def server_folders_sync_progress_partial(request: Request):
    return templates.TemplateResponse(request, "_server_folders_progress.html", {"progress": _library_sync_progress})


def _jobs_rows(session: Session) -> list[dict]:
    rows = []
    for job in jobs.JOBS.values():
        record = session.get(ScheduledJob, job.id)
        minutes = jobs.interval_minutes(job.id, session)
        choices = list(jobs.INTERVAL_CHOICES)
        if all(value != minutes for value, _ in choices):
            choices.insert(0, (minutes, jobs.interval_label(minutes)))
        rows.append(
            {
                "job": job,
                "progress": job.state,
                "available": job.is_available(),
                "interval_minutes": minutes,
                "is_default_interval": record is None or record.interval_minutes is None,
                "default_interval_label": jobs.interval_label(job.default_interval_minutes()),
                "choices": choices,
                "record": record,
                "next_run": scheduler.next_run_time(job.id),
            }
        )
    return rows


@router.get("/jobs", response_class=HTMLResponse)
def jobs_page(request: Request, session: Session = Depends(get_session)):
    return templates.TemplateResponse(
        request,
        "jobs.html",
        {
            "rows": _jobs_rows(session),
            "scheduler_running": scheduler.is_running(),
            "flash": request.query_params.get("flash"),
        },
    )


@router.get("/partials/jobs-table", response_class=HTMLResponse)
def jobs_table_partial(request: Request, session: Session = Depends(get_session)):
    return templates.TemplateResponse(request, "_jobs_table.html", {"rows": _jobs_rows(session)})


@router.post("/jobs/{job_id}/run")
def jobs_run(job_id: str):
    job = jobs.get(job_id)
    if job is None:
        return RedirectResponse("/jobs?flash=Tâche+inconnue", status_code=303)
    if not jobs.start_in_background(job_id):
        return RedirectResponse("/jobs?flash=Cette+tâche+est+déjà+en+cours...", status_code=303)
    return RedirectResponse("/jobs?flash=Tâche+lancée+en+arrière-plan...", status_code=303)


@router.post("/jobs/{job_id}/interval")
def jobs_set_interval(job_id: str, minutes: int = Form(...), session: Session = Depends(get_session)):
    if jobs.get(job_id) is None:
        return RedirectResponse("/jobs?flash=Tâche+inconnue", status_code=303)
    jobs.set_interval(session, job_id, minutes)
    scheduler.reschedule(job_id)
    return RedirectResponse("/jobs?flash=Fréquence+mise+à+jour", status_code=303)
