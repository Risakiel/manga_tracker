"""Files Suwayomi's downloaded CBZ into the Komga library folders.

Port of the user's former Unraid user script "Suwayomi-Manga_Auto": every
CBZ found under `<downloads>/<Source (LANG)>/<Manga title>/` is renamed to
a normalized `Ch_0005.cbz` / `Vol_0012.cbz` and moved into
`<library>/<Manga|Pornhwa>/<folder>/`. The per-source lists the script used
to pick the target library are gone: the category comes from the manga's
Type, confirmed by hand in the Suwayomi menu's "À valider" list.

Safety rules (moves are not undoable):
- a download folder is only touched when it maps to exactly one tracked,
  already validated manga -- unknown or still "à valider" mangas are left
  where they are;
- a CBZ still being written (modified in the last minutes, or not yet a
  valid zip) is skipped until a later run;
- an existing file in the library is only replaced by a strictly better
  one (more pages, or same pages and bigger); anything else goes to the
  conflicts folder, never deleted -- except an exact byte-for-byte
  duplicate, whose Suwayomi copy is removed (same as the script);
- `dry_run=True` computes and logs everything without touching a file.
"""

import filecmp
import logging
import os
import re
import shutil
import time
import zipfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from sqlmodel import Session, select

from app.config import settings
from app.models import Manga, SuwayomiSource, SyncLog, SyncSource, SyncStatus
from app.services import library_client
from app.services.matching import normalize_title

logger = logging.getLogger(__name__)

ProgressCallback = Callable[[int, int], None]

_CHAPTER_RE = re.compile(r"^(?:Chapitre|Chapite|Chapter|Ch)[_\s.-]*([0-9]+)(\.[0-9]+)?.*\.cbz$", re.IGNORECASE)
_VOLUME_RE = re.compile(r"^(?:Volume|Vol)[_\s.-]*([0-9]+)(\.[0-9]+)?.*\.cbz$", re.IGNORECASE)
_IMAGE_EXTENSIONS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".avif")

# Actions, as shown in the history.
MOVED = "déplacé"
DUPLICATE = "doublon identique supprimé"
REPLACED = "remplacé"
CONFLICT = "conflit"
SKIPPED_RECENT = "en cours de téléchargement"
FAILED = "erreur"


def downloads_root() -> Path:
    if settings.suwayomi_downloads_dir:
        return Path(settings.suwayomi_downloads_dir)
    return settings.library_root / "Suwayomi" / "mangas"


def conflicts_root() -> Path:
    if settings.suwayomi_conflicts_dir:
        return Path(settings.suwayomi_conflicts_dir)
    return settings.library_root / "_Suwayomi_Conflicts"


def is_available() -> bool:
    return library_client.is_mounted() and downloads_root().is_dir()


def normalized_name(filename: str) -> str:
    """"Chapitre 5 Ch.5.cbz" -> "Ch_0005.cbz", "Volume 3.5.cbz" ->
    "Vol_0003.5.cbz". Anything after the first number is ignored; an
    unrecognized name is kept as is."""
    for regex, prefix in ((_CHAPTER_RE, "Ch"), (_VOLUME_RE, "Vol")):
        match = regex.match(filename)
        if match:
            return f"{prefix}_{int(match.group(1)):04d}{match.group(2) or ''}.cbz"
    return filename


def count_pages(path: Path) -> int:
    try:
        with zipfile.ZipFile(path) as archive:
            return sum(1 for name in archive.namelist() if name.lower().endswith(_IMAGE_EXTENSIONS))
    except (zipfile.BadZipFile, OSError):
        return 0


def is_complete(path: Path, now: Optional[float] = None) -> bool:
    """A CBZ Suwayomi is still writing is either very recent or not yet a
    readable zip (its central directory is written last)."""
    now = time.time() if now is None else now
    try:
        if now - path.stat().st_mtime < settings.suwayomi_filing_min_age_seconds:
            return False
    except OSError:
        return False
    return zipfile.is_zipfile(path)


def source_folder_name(source: SuwayomiSource) -> str:
    """Suwayomi names a source's download folder "<name> (<LANG>)"."""
    return f"{source.name} ({source.lang.upper()})" if source.lang else source.name


@dataclass
class FileAction:
    source: str
    target: str
    action: str
    detail: str = ""

    def describe(self) -> str:
        text = f"{self.source} → {self.target} : {self.action}"
        return f"{text} ({self.detail})" if self.detail else text


@dataclass
class MangaFiling:
    manga_id: int
    title: str
    destination: str
    actions: list[FileAction] = field(default_factory=list)

    def count(self, action: str) -> int:
        return sum(1 for a in self.actions if a.action == action)

    @property
    def has_problem(self) -> bool:
        return any(a.action in (CONFLICT, FAILED) for a in self.actions)

    def summary(self) -> str:
        parts = [
            f"{self.count(action)} {label}"
            for action, label in (
                (MOVED, "déplacé(s)"),
                (REPLACED, "remplacé(s)"),
                (DUPLICATE, "doublon(s) supprimé(s)"),
                (CONFLICT, "conflit(s)"),
                (SKIPPED_RECENT, "en cours de téléchargement"),
                (FAILED, "erreur(s)"),
            )
            if self.count(action)
        ]
        return ", ".join(parts) or "rien à ranger"


def _download_folders() -> list[Path]:
    """Every `<source>/<manga>/` folder holding at least one CBZ."""
    root = downloads_root()
    if not root.is_dir():
        return []
    folders = []
    for source_dir in sorted(p for p in root.iterdir() if p.is_dir()):
        for manga_dir in sorted(p for p in source_dir.iterdir() if p.is_dir()):
            if any(f.is_file() and f.suffix.lower() == ".cbz" for f in manga_dir.iterdir()):
                folders.append(manga_dir)
    return folders


def _manga_keys(manga: Manga) -> set[str]:
    names = {manga.suwayomi_title, manga.title_en, manga.server_folder}
    return {normalize_title(n) for n in names if n and normalize_title(n)}


def _source_names(session: Session) -> dict[str, str]:
    return {s.source_id: normalize_title(source_folder_name(s)) for s in session.exec(select(SuwayomiSource)).all()}


def match_folder(folder: Path, mangas: list[Manga], source_names: dict[str, str]) -> list[Manga]:
    """Tracked mangas a download folder belongs to: exact (normalized)
    title match only -- a fuzzy match is not good enough to move files.
    When several share the title, the source folder breaks the tie."""
    key = normalize_title(folder.name)
    candidates = [m for m in mangas if key in _manga_keys(m)]
    if len(candidates) > 1:
        source_key = normalize_title(folder.parent.name)
        by_source = [m for m in candidates if source_names.get(m.suwayomi_source_id or "") == source_key]
        if by_source:
            candidates = by_source
    return candidates


def destination_dir(manga: Manga, download_folder: Path) -> Path:
    """The manga's "Dossier serveur" when it names a real folder of its
    category, else a folder named like Suwayomi's (what the script did)."""
    root = library_client.category_root(manga.category)
    if manga.server_folder and (root / manga.server_folder).is_dir():
        return root / manga.server_folder
    return root / download_folder.name


def _file_one(cbz: Path, dest_dir: Path, category_dir: str, dry_run: bool) -> FileAction:
    new_name = normalized_name(cbz.name)
    dest = dest_dir / new_name
    target = f"{category_dir}/{dest_dir.name}/{new_name}"
    if not is_complete(cbz):
        return FileAction(cbz.name, target, SKIPPED_RECENT)

    if not dest.exists():
        if not dry_run:
            dest_dir.mkdir(parents=True, exist_ok=True)
            shutil.move(str(cbz), str(dest))
        return FileAction(cbz.name, target, MOVED)

    if filecmp.cmp(cbz, dest, shallow=False):
        if not dry_run:
            cbz.unlink()
        return FileAction(cbz.name, target, DUPLICATE)

    new_pages, old_pages = count_pages(cbz), count_pages(dest)
    new_size, old_size = cbz.stat().st_size, dest.stat().st_size
    detail = (
        f"ancien {old_pages} p. / {old_size / 1048576:.2f} Mo, "
        f"nouveau {new_pages} p. / {new_size / 1048576:.2f} Mo"
    )
    if new_pages > old_pages or (new_pages == old_pages and new_size > old_size):
        if not dry_run:
            dest.unlink()
            shutil.move(str(cbz), str(dest))
        return FileAction(cbz.name, target, REPLACED, detail)

    # Fewer pages, or same pages but not bigger: keep the library's copy and
    # park the new one in the conflicts folder.
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    conflict_dir = conflicts_root() / category_dir / dest_dir.name
    conflict = conflict_dir / f"{stamp}__{new_name}"
    if not dry_run:
        conflict_dir.mkdir(parents=True, exist_ok=True)
        shutil.move(str(cbz), str(conflict))
    return FileAction(cbz.name, f"{conflicts_root().name}/{category_dir}/{dest_dir.name}/{conflict.name}", CONFLICT, detail)


def _file_folder(manga: Manga, folder: Path, dry_run: bool) -> MangaFiling:
    dest_dir = destination_dir(manga, folder)
    category_dir = library_client.CATEGORY_DIR_NAMES[manga.category]
    filing = MangaFiling(manga_id=manga.id, title=manga.title_en, destination=f"{category_dir}/{dest_dir.name}")
    for cbz in sorted(f for f in folder.iterdir() if f.is_file() and f.suffix.lower() == ".cbz"):
        try:
            filing.actions.append(_file_one(cbz, dest_dir, category_dir, dry_run))
        except OSError as exc:
            logger.exception("could not file %s", cbz)
            filing.actions.append(FileAction(cbz.name, filing.destination, FAILED, str(exc)))
    if not dry_run and any(a.action in (MOVED, REPLACED) for a in filing.actions):
        if manga.server_folder != dest_dir.name:
            manga.server_folder = dest_dir.name
            manga.updated_at = datetime.now(timezone.utc)
    return filing


def _cleanup_empty_dirs() -> None:
    root = downloads_root()
    if not root.is_dir():
        return
    for dirpath, _dirnames, _files in os.walk(root, topdown=False):
        path = Path(dirpath)
        if path == root:
            continue
        try:
            path.rmdir()  # only succeeds when empty
        except OSError:
            pass


def _check(dry_run: bool) -> Optional[str]:
    """Why filing can't run right now, or None. A simulation only needs to
    read the share; a real run needs it writable."""
    if not library_client.is_mounted():
        return f"partage NAS non monté ({settings.library_root})"
    if not downloads_root().is_dir():
        return f"dossier de téléchargements Suwayomi introuvable ({downloads_root()})"
    if not dry_run and not os.access(settings.library_root, os.W_OK):
        return (
            f"le partage NAS ({settings.library_root}) est monté en lecture seule : "
            "passe le chemin /library en Read/Write dans le conteneur"
        )
    return None


def _log(session: Session, filing: MangaFiling, dry_run: bool) -> None:
    prefix = "[simulation] " if dry_run else ""
    lines = [f"{prefix}Rangement vers {filing.destination} : {filing.summary()}"]
    lines += [f"• {a.describe()}" for a in filing.actions if a.action != SKIPPED_RECENT]
    session.add(
        SyncLog(
            manga_id=filing.manga_id,
            source=SyncSource.files,
            status=SyncStatus.error if filing.has_problem else SyncStatus.success,
            message="\n".join(lines),
        )
    )


def file_manga(session: Session, manga: Manga, dry_run: bool = False) -> dict:
    """Files the downloads of one manga (the "Valider" button)."""
    error = _check(dry_run)
    if error:
        session.add(SyncLog(manga_id=manga.id, source=SyncSource.files, status=SyncStatus.error, message=error))
        session.commit()
        return {"moved": 0, "conflicts": 0, "error": error}

    mangas = session.exec(select(Manga)).all()
    source_names = _source_names(session)
    result = {"moved": 0, "conflicts": 0}
    for folder in _download_folders():
        matches = match_folder(folder, mangas, source_names)
        if len(matches) != 1 or matches[0].id != manga.id:
            continue
        filing = _file_folder(manga, folder, dry_run)
        _log(session, filing, dry_run)
        result["moved"] += filing.count(MOVED) + filing.count(REPLACED)
        result["conflicts"] += filing.count(CONFLICT)
    session.add(manga)
    session.commit()
    if not dry_run:
        _cleanup_empty_dirs()
    return result


def file_all(session: Session, progress_callback: Optional[ProgressCallback] = None, dry_run: bool = False) -> dict:
    """Files every download folder that maps to a validated manga (the
    scheduled job). Unknown folders and mangas still "à valider" are left
    in place and only counted."""
    result = {"moved": 0, "conflicts": 0, "waiting": 0, "unknown": 0}
    error = _check(dry_run)
    if error:
        session.add(SyncLog(manga_id=None, source=SyncSource.files, status=SyncStatus.error, message=error))
        session.commit()
        return {**result, "error": error}

    mangas = session.exec(select(Manga)).all()
    source_names = _source_names(session)
    folders = _download_folders()
    unknown: list[str] = []
    for i, folder in enumerate(folders, start=1):
        matches = match_folder(folder, mangas, source_names)
        if len(matches) != 1:
            unknown.append(f"{folder.parent.name}/{folder.name}" + (" (plusieurs mangas possibles)" if matches else ""))
        elif matches[0].suwayomi_review_pending:
            result["waiting"] += 1
        else:
            manga = matches[0]
            filing = _file_folder(manga, folder, dry_run)
            session.add(manga)
            _log(session, filing, dry_run)
            session.commit()
            result["moved"] += filing.count(MOVED) + filing.count(REPLACED)
            result["conflicts"] += filing.count(CONFLICT)
        if progress_callback:
            progress_callback(i, len(folders))
    result["unknown"] = len(unknown)
    if dry_run:
        session.add(
            SyncLog(
                manga_id=None,
                source=SyncSource.files,
                status=SyncStatus.success,
                message=(
                    f"[simulation] Bilan : {result['moved']} CBZ seraient rangés, {result['conflicts']} conflit(s), "
                    f"{result['waiting']} manga(s) à valider d'abord, {result['unknown']} dossier(s) non suivi(s)"
                ),
            )
        )
    # Listed only in a simulation: a real run every 30 min would flood the
    # history with the same untracked folders (the Suwayomi page lists them).
    if unknown and dry_run:
        session.add(
            SyncLog(
                manga_id=None,
                source=SyncSource.files,
                status=SyncStatus.success,
                message=f"[simulation] Dossiers Suwayomi laissés en place (aucun manga suivi correspondant) :\n"
                + "\n".join(f"• {name}" for name in unknown),
            )
        )
    session.commit()
    if not dry_run:
        _cleanup_empty_dirs()
    return result


@dataclass
class DownloadFolder:
    path: str
    cbz_count: int
    status: str  # "ready", "waiting" (manga à valider), "unknown", "ambiguous"
    manga_id: Optional[int] = None
    manga_title: str = ""
    destination: str = ""


def download_overview(session: Session) -> list[DownloadFolder]:
    """What is waiting in Suwayomi's download folder, for the Suwayomi page."""
    if not is_available():
        return []
    mangas = session.exec(select(Manga)).all()
    source_names = _source_names(session)
    rows = []
    for folder in _download_folders():
        count = sum(1 for f in folder.iterdir() if f.is_file() and f.suffix.lower() == ".cbz")
        matches = match_folder(folder, mangas, source_names)
        row = DownloadFolder(path=f"{folder.parent.name}/{folder.name}", cbz_count=count, status="unknown")
        if len(matches) > 1:
            row.status = "ambiguous"
        elif matches:
            manga = matches[0]
            dest = destination_dir(manga, folder)
            row.status = "waiting" if manga.suwayomi_review_pending else "ready"
            row.manga_id, row.manga_title = manga.id, manga.title_en
            row.destination = f"{library_client.CATEGORY_DIR_NAMES[manga.category]}/{dest.name}"
        rows.append(row)
    return rows
