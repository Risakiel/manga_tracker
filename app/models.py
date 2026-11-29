import json
from datetime import datetime, timezone
from enum import Enum
from typing import Optional

from sqlmodel import Column, Field, SQLModel, Text


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Category(str, Enum):
    manga = "manga"
    pornhwa = "pornhwa"


class Status(str, Enum):
    ongoing = "ongoing"
    complete = "complete"
    hiatus = "hiatus"
    cancelled = "cancelled"
    dropped = "dropped"
    unknown = "unknown"


class SyncSource(str, Enum):
    mangaupdates = "mangaupdates"
    anilist = "anilist"
    mangadex = "mangadex"
    suwayomi = "suwayomi"
    komga = "komga"
    library = "library"
    excel = "excel"
    # One row per run of a scheduled/manual job (see app/services/jobs.py).
    job = "job"
    # Suwayomi CBZ moved into the library folders (app/services/suwayomi_files.py).
    files = "files"


class SyncStatus(str, Enum):
    success = "success"
    error = "error"
    running = "running"


class ChapterSource(str, Enum):
    """Which source's chapter count counts as "the" latest chapter for the
    dashboard's "en retard" figure. AniList is deliberately not an option
    here -- its chapter count is only meaningful for completed series, so
    it's shown/linked like the other two sources but never authoritative."""

    mangaupdates = "mangaupdates"
    mangadex = "mangadex"


class ReadingUnit(str, Enum):
    """What one downloaded item of a manga is: a chapter or a whole volume.
    Decides which MangaUpdates figure "Dernier chapitre retenu" and the
    "en retard" count are compared against -- comparing 17 downloaded
    volumes to an 85-chapter count made every volume-based manga look
    hopelessly behind."""

    chapters = "chapters"
    volumes = "volumes"


class Manga(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)

    category: Category = Field(default=Category.manga, index=True)
    title_en: str = Field(index=True)
    server_folder: str = Field(index=True)

    mangaupdates_url: str = ""
    mangaupdates_id: Optional[int] = Field(default=None, index=True)
    needs_manual_match: bool = Field(default=False, index=True)
    match_candidates_json: Optional[str] = Field(default=None, sa_column=Column(Text))

    # AniList and MangaDex links, resolved/refreshed the same way as the
    # MangaUpdates ones above (see sync_service.py) -- kept as their own
    # nullable columns (not required, unlike the original MangaUpdates
    # fields) since they're an optional add-on for existing rows.
    anilist_url: Optional[str] = None
    anilist_id: Optional[int] = Field(default=None, index=True)
    anilist_latest_chapter: Optional[float] = None
    anilist_needs_manual_match: Optional[bool] = Field(default=None, index=True)
    anilist_match_candidates_json: Optional[str] = Field(default=None, sa_column=Column(Text))

    mangadex_url: Optional[str] = None
    mangadex_id: Optional[str] = Field(default=None, index=True)
    mangadex_latest_chapter: Optional[float] = None
    mangadex_needs_manual_match: Optional[bool] = Field(default=None, index=True)
    mangadex_match_candidates_json: Optional[str] = Field(default=None, sa_column=Column(Text))

    # Which source's chapter count drives `chapters_behind` below. None
    # means "use the default order" (MangaUpdates, falling back to
    # MangaDex) -- see `authoritative_latest_chapter`.
    preferred_chapter_source: Optional[ChapterSource] = Field(default=None, index=True)

    status_raw: str = ""
    status: Status = Field(default=Status.unknown, index=True)

    baseline_chapter_count: Optional[float] = None
    mu_latest_chapter: Optional[float] = None
    # Volume count from MangaUpdates ("26 Volumes (Ongoing)" in its status,
    # else the highest volume among its latest releases) -- the figure used
    # instead of mu_latest_chapter when the manga is downloaded by volume.
    mu_latest_volume: Optional[float] = None

    # Chapters or volumes, auto-detected from the Komga book titles
    # ("Volume 4" vs "Ch.5") unless set by hand on the detail page
    # (reading_unit_pinned), in which case detection never overrides it.
    # NULL = not detected yet, treated as chapters.
    reading_unit: Optional[ReadingUnit] = Field(default=None, index=True)
    reading_unit_pinned: Optional[bool] = None
    # Which detector last set reading_unit: "suwayomi" (chapter names from
    # the Suwayomi API -- preferred, it's where the files come from) or
    # "komga" (book titles). Once Suwayomi has decided, Komga no longer does.
    reading_unit_detected_by: Optional[str] = None

    # Set on mangas auto-created by the Suwayomi sync: their category
    # (guessed from the genres) and reading unit still have to be checked by
    # hand in the Suwayomi menu, which will later decide where the files are
    # filed. NULL/False = nothing to review (every row that predates this).
    suwayomi_review_pending: Optional[bool] = Field(default=None, index=True)

    suwayomi_manga_id: Optional[int] = Field(default=None, index=True)
    # Title as Suwayomi knows it, refreshed on every Suwayomi sync: it names
    # the manga's download folder, which is how its CBZ are found and filed.
    suwayomi_title: Optional[str] = None
    suwayomi_chapter_count: Optional[int] = None
    suwayomi_categories_json: str = Field(default="[]", sa_column=Column(Text))
    # Suwayomi source (64-bit id, as text) the manga is read from -- refreshed
    # on every Suwayomi sync and resolved to its extension through the
    # suwayomi_source / suwayomi_extension tables. "0" is Suwayomi's local source.
    suwayomi_source_id: Optional[str] = Field(default=None, index=True)

    komga_series_id: Optional[str] = Field(default=None, index=True)
    komga_books_count: Optional[int] = None
    komga_books_read_count: Optional[int] = None
    # What Komga itself says about the linked series, refreshed on every
    # Komga sync -- shown in the detail page's "Komga" box so a wrong or
    # stale link is visible at a glance. All nullable: added after the
    # fact, existing rows just show "?" until their next Komga sync.
    komga_series_name: Optional[str] = None
    komga_library_name: Optional[str] = None
    komga_folder_path: Optional[str] = None
    komga_mangaupdates_url: Optional[str] = None
    komga_links_locked: Optional[bool] = None
    # How the series was linked ("id", "manuel", "mangaupdates", "dossier",
    # "titre") -- and whether the user pinned it by hand, in which case the
    # automatic matching never re-links this manga to another series.
    komga_match_method: Optional[str] = None
    komga_id_pinned: Optional[bool] = None
    komga_synced_at: Optional[datetime] = None
    komga_sync_error: Optional[str] = Field(default=None, sa_column=Column(Text))
    # The cover_url last sent to Komga as the series poster (or deliberately
    # not sent because Komga already had a poster chosen by hand) -- lets the
    # routine sync skip the poster check once it's been handled, and re-run
    # it when our cover changes.
    komga_cover_pushed_url: Optional[str] = None
    komga_cover_kept: Optional[bool] = None

    author: str = ""
    artist: str = ""
    genres_json: str = Field(default="[]", sa_column=Column(Text))
    alt_titles_json: str = Field(default="[]", sa_column=Column(Text))
    cover_url: str = ""
    description: str = Field(default="", sa_column=Column(Text))

    last_synced_at: Optional[datetime] = None
    sync_error: Optional[str] = None

    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)

    @property
    def genres(self) -> list[str]:
        return json.loads(self.genres_json or "[]")

    @genres.setter
    def genres(self, value: list[str]) -> None:
        self.genres_json = json.dumps(value)

    @property
    def suwayomi_categories(self) -> list[str]:
        return json.loads(self.suwayomi_categories_json or "[]")

    @suwayomi_categories.setter
    def suwayomi_categories(self, value: list[str]) -> None:
        self.suwayomi_categories_json = json.dumps(value)

    @property
    def alt_titles(self) -> list[str]:
        return json.loads(self.alt_titles_json or "[]")

    @alt_titles.setter
    def alt_titles(self, value: list[str]) -> None:
        self.alt_titles_json = json.dumps(value)

    @property
    def match_candidates(self) -> list[dict]:
        return json.loads(self.match_candidates_json or "[]")

    @match_candidates.setter
    def match_candidates(self, value: list[dict]) -> None:
        self.match_candidates_json = json.dumps(value)

    @property
    def anilist_match_candidates(self) -> list[dict]:
        return json.loads(self.anilist_match_candidates_json or "[]")

    @anilist_match_candidates.setter
    def anilist_match_candidates(self, value: list[dict]) -> None:
        self.anilist_match_candidates_json = json.dumps(value)

    @property
    def mangadex_match_candidates(self) -> list[dict]:
        return json.loads(self.mangadex_match_candidates_json or "[]")

    @mangadex_match_candidates.setter
    def mangadex_match_candidates(self, value: list[dict]) -> None:
        self.mangadex_match_candidates_json = json.dumps(value)

    @property
    def unit(self) -> ReadingUnit:
        return self.reading_unit or ReadingUnit.chapters

    @property
    def is_volumes(self) -> bool:
        return self.unit == ReadingUnit.volumes

    @property
    def authoritative_latest_chapter(self) -> Optional[float]:
        """The latest volume (MangaUpdates) for a volume-based manga --
        MangaDex/AniList only count chapters, so no fallback there. Else
        the chapter count `chapters_behind` is computed from: the
        preferred source (MangaUpdates by default) if it has one, else
        whichever of MangaUpdates/MangaDex does -- AniList is excluded, see
        ChapterSource."""
        if self.is_volumes:
            return self.mu_latest_volume
        source = self.preferred_chapter_source or ChapterSource.mangaupdates
        preferred = self.mangadex_latest_chapter if source == ChapterSource.mangadex else self.mu_latest_chapter
        if preferred is not None:
            return preferred
        return self.mu_latest_chapter if self.mu_latest_chapter is not None else self.mangadex_latest_chapter

    @property
    def chapters_behind(self) -> Optional[float]:
        latest = self.authoritative_latest_chapter
        if self.suwayomi_chapter_count is None or latest is None:
            return None
        return max(latest - self.suwayomi_chapter_count, 0)

    @property
    def komga_mangaupdates_status(self) -> str:
        """Compares the MangaUpdates link Komga holds against ours:
        "same", "different", "missing_komga", "missing_ours" or "unknown"
        (never synced with Komga yet)."""
        if not self.komga_series_id or self.komga_synced_at is None:
            return "unknown"
        if not self.mangaupdates_url:
            return "missing_ours"
        if not self.komga_mangaupdates_url:
            return "missing_komga"
        from app.services.mangaupdates_client import same_series_url

        return "same" if same_series_url(self.mangaupdates_url, self.komga_mangaupdates_url) else "different"

    @property
    def komga_unread_count(self) -> Optional[int]:
        if self.komga_books_count is None or self.komga_books_read_count is None:
            return None
        return max(self.komga_books_count - self.komga_books_read_count, 0)


class SyncLog(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    manga_id: Optional[int] = Field(default=None, foreign_key="manga.id", index=True)
    source: SyncSource
    status: SyncStatus
    message: str = Field(default="", sa_column=Column(Text))
    created_at: datetime = Field(default_factory=utcnow, index=True)
    # Only set on SyncSource.job rows: which job ran, who triggered it
    # ("planifié" / "manuel") and when it ended (created_at = start).
    job_id: Optional[str] = Field(default=None, index=True)
    trigger: Optional[str] = None
    finished_at: Optional[datetime] = None

    @property
    def duration_seconds(self) -> Optional[float]:
        if self.finished_at is None:
            return None
        start, end = self.created_at, self.finished_at
        if (start.tzinfo is None) != (end.tzinfo is None):
            start, end = start.replace(tzinfo=None), end.replace(tzinfo=None)
        return max((end - start).total_seconds(), 0.0)


class ScheduledJob(SQLModel, table=True):
    """Per-job scheduling settings and last-run bookkeeping for the
    "Planification de tâches" page. One row per job id from
    app/services/jobs.py, created lazily the first time the job runs or its
    interval is changed. interval_minutes overrides the env-var default
    (NULL = use the default, 0 = disabled)."""

    job_id: str = Field(primary_key=True)
    interval_minutes: Optional[int] = None
    last_started_at: Optional[datetime] = None
    last_finished_at: Optional[datetime] = None
    last_status: str = ""
    last_message: str = Field(default="", sa_column=Column(Text))


class SuwayomiExtension(SQLModel, table=True):
    """An extension installed in Suwayomi, mirrored by the daily
    "suwayomi_extensions_sync" job. Never deleted: when an extension is
    uninstalled from Suwayomi its row is only flagged inactive
    (is_active=False, deactivated_at set) so its history -- and the folder
    mapping built on top of it later -- isn't lost. Reinstalling it flips
    the same row back to active."""

    __tablename__ = "suwayomi_extension"

    id: Optional[int] = Field(default=None, primary_key=True)
    # Suwayomi's stable identifier, e.g. "eu.kanade.tachiyomi.extension.fr.animesama".
    pkg_name: str = Field(index=True, unique=True)
    name: str = ""
    lang: str = ""
    version_name: str = ""
    version_code: Optional[int] = None
    is_nsfw: bool = False
    is_obsolete: bool = False
    has_update: bool = False
    icon_url: Optional[str] = None

    is_active: bool = Field(default=True, index=True)
    first_seen_at: datetime = Field(default_factory=utcnow)
    last_seen_at: datetime = Field(default_factory=utcnow)
    deactivated_at: Optional[datetime] = None
    updated_at: datetime = Field(default_factory=utcnow)


class SuwayomiSource(SQLModel, table=True):
    """One source provided by a Suwayomi extension (most extensions have a
    single source, multi-language ones have several). Same soft-delete
    rule as SuwayomiExtension: a source that disappears from Suwayomi is
    flagged inactive, never removed."""

    __tablename__ = "suwayomi_source"

    id: Optional[int] = Field(default=None, primary_key=True)
    # Suwayomi's source id is a 64-bit "LongString" -- stored as text.
    source_id: str = Field(index=True, unique=True)
    extension_pkg_name: str = Field(index=True)
    name: str = ""
    display_name: str = ""
    lang: str = ""
    is_nsfw: bool = False

    is_active: bool = Field(default=True, index=True)
    first_seen_at: datetime = Field(default_factory=utcnow)
    last_seen_at: datetime = Field(default_factory=utcnow)
    deactivated_at: Optional[datetime] = None
    updated_at: datetime = Field(default_factory=utcnow)


class SuwayomiCategory(SQLModel, table=True):
    """A user-created Suwayomi category, refreshed on every Suwayomi sync so
    the dashboard can show one counter per category -- in Suwayomi's own
    order, and including categories that currently hold no manga."""

    __tablename__ = "suwayomi_category"

    id: Optional[int] = Field(default=None, primary_key=True)
    name: str = Field(index=True, unique=True)
    position: int = 0
