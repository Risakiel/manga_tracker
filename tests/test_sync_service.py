import httpx
import respx
from sqlmodel import Session, SQLModel, create_engine, select

from app.config import settings
from app.models import Category, ChapterSource, Manga, ReadingUnit, Status
from app.services import anilist_client, komga_client, mangadex_client, mangaupdates_client, suwayomi_client
from app.services.sync_service import (
    apply_identify,
    push_authors_to_komga,
    push_cover_to_komga,
    search_identify_candidates,
    sync_all_manga_sources,
    sync_komga_library,
    sync_manga_all_sources,
    sync_manga_with_mangaupdates,
    sync_suwayomi_library,
)


def _session():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False})
    SQLModel.metadata.create_all(engine)
    return Session(engine)


@respx.mock
def test_suwayomi_sync_updates_matched_manga_categories_and_chapter_count(monkeypatch):
    session = _session()
    session.add(
        Manga(
            category=Category.manga,
            title_en="Existing Manga",
            server_folder="Existing Manga",
            mangaupdates_url="https://www.mangaupdates.com/series/kljw00c/existing-manga",
        )
    )
    session.commit()

    monkeypatch.setattr(
        suwayomi_client,
        "fetch_library",
        lambda client=None: [
            suwayomi_client.SuwayomiManga(
                id=1,
                title="Existing Manga",
                download_count=42,
                categories=["À suivre"],
            )
        ],
    )

    result = sync_suwayomi_library(session)

    assert result == {"matched": 1, "created": 0}
    manga = session.exec(select(Manga)).one()
    assert manga.suwayomi_manga_id == 1
    assert manga.suwayomi_chapter_count == 42
    assert manga.suwayomi_categories == ["À suivre"]


@respx.mock
def test_suwayomi_sync_auto_creates_unmatched_entries_with_type_guessed_from_genre(monkeypatch):
    session = _session()

    monkeypatch.setattr(
        suwayomi_client,
        "fetch_library",
        lambda client=None: [
            suwayomi_client.SuwayomiManga(
                id=10,
                title="Brand New Adult Title",
                genres=["Romance", "Hentai"],
                download_count=5,
                categories=["Terminé"],
                thumbnail_url="http://suwayomi.local/thumb/10",
            ),
            suwayomi_client.SuwayomiManga(
                id=11,
                title="Brand New Regular Title",
                genres=["Action", "Shonen"],
                download_count=3,
                categories=[],
            ),
        ],
    )
    # Neither title matches anything on MangaUpdates -- new manga should end
    # up with an empty link and flagged for manual review, not crash.
    respx.post("https://api.mangaupdates.com/v1/series/search").mock(
        return_value=httpx.Response(200, json={"results": []})
    )

    result = sync_suwayomi_library(session)

    assert result == {"matched": 0, "created": 2}
    mangas = {m.title_en: m for m in session.exec(select(Manga)).all()}

    adult = mangas["Brand New Adult Title"]
    assert adult.category == Category.pornhwa
    assert adult.suwayomi_manga_id == 10
    assert adult.suwayomi_chapter_count == 5
    assert adult.suwayomi_categories == ["Terminé"]
    assert adult.cover_url == "http://suwayomi.local/thumb/10"
    assert adult.mangaupdates_url == ""
    assert adult.needs_manual_match is True

    regular = mangas["Brand New Regular Title"]
    assert regular.category == Category.manga


@respx.mock
def test_suwayomi_sync_handles_duplicate_titles_as_separate_entries(monkeypatch):
    # Real-world case: the same title added to Suwayomi twice under different
    # source IDs. Both should end up tracked, not collide onto one row.
    session = _session()
    session.add(
        Manga(
            category=Category.manga,
            title_en="Duplicated Title",
            server_folder="Duplicated Title",
            mangaupdates_url="https://www.mangaupdates.com/series/kljw00c/duplicated-title",
        )
    )
    session.commit()

    monkeypatch.setattr(
        suwayomi_client,
        "fetch_library",
        lambda client=None: [
            suwayomi_client.SuwayomiManga(id=627, title="Duplicated Title", download_count=10),
            suwayomi_client.SuwayomiManga(id=628, title="Duplicated Title", download_count=20),
        ],
    )
    respx.post("https://api.mangaupdates.com/v1/series/search").mock(
        return_value=httpx.Response(200, json={"results": []})
    )

    result = sync_suwayomi_library(session)

    assert result == {"matched": 1, "created": 1}
    rows = session.exec(select(Manga).where(Manga.title_en == "Duplicated Title")).all()
    assert len(rows) == 2
    suwayomi_ids = {m.suwayomi_manga_id for m in rows}
    assert suwayomi_ids == {627, 628}


@respx.mock
def test_suwayomi_sync_uses_real_folder_name_when_library_mounted(tmp_path, monkeypatch):
    (tmp_path / "Manga" / "DICE_ The Cube that Changes Everything").mkdir(parents=True)
    monkeypatch.setattr(settings, "library_root", tmp_path)

    session = _session()
    monkeypatch.setattr(
        suwayomi_client,
        "fetch_library",
        lambda client=None: [
            suwayomi_client.SuwayomiManga(id=1, title="DICE: The Cube that Changes Everything", download_count=1)
        ],
    )
    respx.post("https://api.mangaupdates.com/v1/series/search").mock(
        return_value=httpx.Response(200, json={"results": []})
    )

    sync_suwayomi_library(session)

    manga = session.exec(select(Manga)).one()
    assert manga.server_folder == "DICE_ The Cube that Changes Everything"


def test_suwayomi_sync_reports_unavailable_server(monkeypatch):
    session = _session()

    def _raise(client=None):
        raise suwayomi_client.SuwayomiUnavailable("SUWAYOMI_URL is not configured")

    monkeypatch.setattr(suwayomi_client, "fetch_library", _raise)

    result = sync_suwayomi_library(session)
    assert result["error"] == "SUWAYOMI_URL is not configured"


def _patch_komga(
    monkeypatch, library_ids, series_by_library, updates=None, scans=None, thumbnails=None, uploads=None, books=None
):
    monkeypatch.setattr(komga_client, "list_library_ids", lambda client=None: library_ids)
    if books is not None:
        monkeypatch.setattr(komga_client, "fetch_books", lambda series_id, client=None: books.get(series_id, []))
    monkeypatch.setattr(
        komga_client, "fetch_series_thumbnails", lambda series_id, client=None: (thumbnails or {}).get(series_id, [])
    )
    monkeypatch.setattr(
        komga_client,
        "upload_series_thumbnail",
        lambda series_id, content, content_type, client=None: uploads.append((series_id, content, content_type))
        if uploads is not None
        else None,
    )
    monkeypatch.setattr(komga_client, "fetch_series", lambda library_id, client=None: series_by_library[library_id])
    monkeypatch.setattr(
        komga_client,
        "trigger_library_scan",
        lambda library_id, client=None: scans.append(library_id) if scans is not None else None,
    )
    if updates is not None:
        monkeypatch.setattr(
            komga_client, "update_metadata", lambda series_id, patch, client=None: updates.append((series_id, patch))
        )


def test_komga_sync_matches_by_mangaupdates_link(monkeypatch):
    session = _session()
    session.add(
        Manga(
            category=Category.pornhwa,
            title_en="100% personal",
            server_folder="totally different folder name",
            mangaupdates_url="https://www.mangaupdates.com/series/kljw00c/100-personal",
        )
    )
    session.commit()

    series = komga_client.KomgaSeries(
        id="series-1",
        library_id="lib-pornhwa",
        name="100% Personal",
        books_count=32,
        books_read_count=10,
        mangaupdates_url="https://www.mangaupdates.com/series/kljw00c/100-personal",
        summary_locked=True,
        genres_locked=True,
        alternate_titles_locked=True,
        links_locked=True,
    )
    _patch_komga(monkeypatch, {Category.pornhwa: "lib-pornhwa"}, {"lib-pornhwa": [series]})

    result = sync_komga_library(session)

    assert result["matched"] == 1
    assert result["unmatched"] == 0
    manga = session.exec(select(Manga)).one()
    assert manga.komga_series_id == "series-1"
    assert manga.komga_books_count == 32
    assert manga.komga_books_read_count == 10


def test_komga_sync_ignores_an_implausible_mangaupdates_link_match(monkeypatch):
    # A MangaUpdates link on the Komga side can be stale or simply wrong
    # (set by hand, or by another tool like komf) -- if the series it points
    # at doesn't plausibly look like the tracked manga at all, it must not
    # be trusted just because the series_id happens to match.
    session = _session()
    session.add(
        Manga(
            category=Category.manga,
            title_en="Correct Title",
            server_folder="Correct Title",
            mangaupdates_url="https://www.mangaupdates.com/series/kljw00c/correct-title",
        )
    )
    session.commit()

    series = komga_client.KomgaSeries(
        id="series-12",
        library_id="lib-manga",
        name="A Totally Different Manga",
        books_count=3,
        books_read_count=1,
        mangaupdates_url="https://www.mangaupdates.com/series/kljw00c/correct-title",
    )
    _patch_komga(monkeypatch, {Category.manga: "lib-manga"}, {"lib-manga": [series]})

    result = sync_komga_library(session)

    assert result["matched"] == 0
    assert result["unmatched"] == 1
    manga = session.exec(select(Manga)).one()
    assert manga.komga_series_id is None


def test_komga_sync_matches_by_folder_name_when_no_mu_link(monkeypatch):
    session = _session()
    session.add(
        Manga(
            category=Category.manga,
            title_en="Some Title",
            server_folder="Exact Folder Name",
            mangaupdates_url="",
        )
    )
    session.commit()

    series = komga_client.KomgaSeries(
        id="series-2", library_id="lib-manga", name="Exact Folder Name", books_count=10, books_read_count=2
    )
    _patch_komga(monkeypatch, {Category.manga: "lib-manga"}, {"lib-manga": [series]})

    result = sync_komga_library(session)
    assert result["matched"] == 1
    manga = session.exec(select(Manga)).one()
    assert manga.komga_series_id == "series-2"


def test_komga_sync_reports_unmatched_without_creating_rows(monkeypatch):
    session = _session()
    series = komga_client.KomgaSeries(
        id="series-3", library_id="lib-manga", name="Totally Unrelated Series", books_count=1, books_read_count=0
    )
    _patch_komga(monkeypatch, {Category.manga: "lib-manga"}, {"lib-manga": [series]})

    result = sync_komga_library(session)
    assert result == {"matched": 0, "unmatched": 1, "pushed": 0}
    assert session.exec(select(Manga)).all() == []


def test_komga_sync_pushes_only_missing_unlocked_fields(monkeypatch):
    session = _session()
    # genres/alt_titles are properties backed by a *_json column, not real
    # SQLModel fields -- passing them as constructor kwargs is silently
    # dropped, so they must be set post-construction.
    manga = Manga(
        category=Category.manga,
        title_en="Enriched Title",
        server_folder="Enriched Title",
        mangaupdates_url="https://www.mangaupdates.com/series/kljw00c/enriched",
        description="Our description",
    )
    manga.genres = ["Action"]
    manga.alt_titles = ["Alt One"]
    session.add(manga)
    session.commit()

    updates = []
    series = komga_client.KomgaSeries(
        id="series-4",
        library_id="lib-manga",
        name="Enriched Title",
        books_count=5,
        books_read_count=1,
        summary="",  # blank + unlocked -> should be pushed
        summary_locked=False,
        genres=["Existing Genre"],  # already has genres -> must NOT be overwritten
        genres_locked=False,
        alternate_titles=[],
        alternate_titles_locked=True,  # locked -> must NOT be pushed even though empty
        mangaupdates_url=None,
        links_locked=False,
        raw_links=[{"label": "Other", "url": "https://example.com"}],
    )
    _patch_komga(monkeypatch, {Category.manga: "lib-manga"}, {"lib-manga": [series]}, updates=updates)

    result = sync_komga_library(session)

    assert result["matched"] == 1
    assert result["pushed"] == 1
    assert len(updates) == 1
    series_id, patch = updates[0]
    assert series_id == "series-4"
    assert patch["summary"] == "Our description"
    assert "genres" not in patch
    assert "alternateTitles" not in patch
    assert patch["links"] == [
        {"label": "Other", "url": "https://example.com"},
        {"label": "MangaUpdates", "url": "https://www.mangaupdates.com/series/kljw00c/enriched"},
    ]


def test_komga_sync_pushed_alternate_titles_have_a_non_blank_label(monkeypatch):
    # Regression: Komga rejects the *entire* patch (400, including summary
    # and genres) if any alternateTitles[].label is blank -- confirmed live.
    session = _session()
    manga = Manga(
        category=Category.manga,
        title_en="Alt Titles Title",
        server_folder="Alt Titles Title",
        mangaupdates_url="",
    )
    manga.alt_titles = ["First Alt", "Second Alt"]
    session.add(manga)
    session.commit()

    updates = []
    series = komga_client.KomgaSeries(
        id="series-6",
        library_id="lib-manga",
        name="Alt Titles Title",
        books_count=1,
        books_read_count=0,
        alternate_titles=[],
        alternate_titles_locked=False,
    )
    _patch_komga(monkeypatch, {Category.manga: "lib-manga"}, {"lib-manga": [series]}, updates=updates)

    sync_komga_library(session)

    assert len(updates) == 1
    patch = updates[0][1]
    assert all(entry["label"] for entry in patch["alternateTitles"])


def test_komga_sync_pushes_suwayomi_categories_as_prefixed_tags(monkeypatch):
    session = _session()
    manga = Manga(
        category=Category.manga,
        title_en="Tagged Title",
        server_folder="Tagged Title",
        mangaupdates_url="",
    )
    manga.suwayomi_categories = ["Terminé"]
    session.add(manga)
    session.commit()

    updates = []
    series = komga_client.KomgaSeries(
        id="series-7", library_id="lib-manga", name="Tagged Title", books_count=1, books_read_count=0, tags=[]
    )
    _patch_komga(monkeypatch, {Category.manga: "lib-manga"}, {"lib-manga": [series]}, updates=updates)

    sync_komga_library(session)

    assert len(updates) == 1
    assert updates[0][1]["tags"] == ["0-Suwayomi: Terminé"]


def test_komga_sync_keeps_non_suwayomi_tags_while_updating_the_rest(monkeypatch):
    # The Suwayomi category can change over time (e.g. "En cours" -> "Terminé"),
    # so unlike genres/summary this tag subset is replaced every run -- but a
    # tag the user (or another tool) added by hand must survive untouched.
    # Also doubles as the migration case: a tag pushed before the "0-"
    # sort-order fix (plain "Suwayomi: ...") must be replaced, not left
    # behind as an unrecognized duplicate.
    session = _session()
    manga = Manga(
        category=Category.manga,
        title_en="Retagged Title",
        server_folder="Retagged Title",
        mangaupdates_url="",
    )
    manga.suwayomi_categories = ["Terminé"]
    session.add(manga)
    session.commit()

    updates = []
    series = komga_client.KomgaSeries(
        id="series-8",
        library_id="lib-manga",
        name="Retagged Title",
        books_count=1,
        books_read_count=0,
        tags=["Suwayomi: En cours", "My Own Tag"],
    )
    _patch_komga(monkeypatch, {Category.manga: "lib-manga"}, {"lib-manga": [series]}, updates=updates)

    sync_komga_library(session)

    assert len(updates) == 1
    assert sorted(updates[0][1]["tags"]) == ["0-Suwayomi: Terminé", "My Own Tag"]


def test_komga_sync_skips_tags_when_locked(monkeypatch):
    session = _session()
    manga = Manga(
        category=Category.manga,
        title_en="Locked Tags Title",
        server_folder="Locked Tags Title",
        mangaupdates_url="",
    )
    manga.suwayomi_categories = ["Terminé"]
    session.add(manga)
    session.commit()

    updates = []
    series = komga_client.KomgaSeries(
        id="series-9",
        library_id="lib-manga",
        name="Locked Tags Title",
        books_count=1,
        books_read_count=0,
        tags=[],
        tags_locked=True,
    )
    _patch_komga(monkeypatch, {Category.manga: "lib-manga"}, {"lib-manga": [series]}, updates=updates)

    result = sync_komga_library(session)

    assert result["pushed"] == 0
    assert updates == []


@respx.mock
def test_komga_sync_push_goes_through_a_real_authenticated_client(monkeypatch):
    """End-to-end regression test for a real bug: sync_komga_library once
    passed a plain, unauthenticated httpx.Client into update_metadata, so
    every push silently 401'd against the real server. This test does NOT
    monkeypatch update_metadata -- it lets the real client/request path run,
    mocked only at the HTTP layer, so a missing auth header fails loudly."""
    monkeypatch.setattr(settings, "komga_url", "http://komga.local:25600")
    monkeypatch.setattr(settings, "komga_api_key", "test-api-key")

    session = _session()
    session.add(
        Manga(
            category=Category.manga,
            title_en="Real Push Path",
            server_folder="Real Push Path",
            mangaupdates_url="https://www.mangaupdates.com/series/kljw00c/real-push-path",
            description="Our description",
        )
    )
    session.commit()

    monkeypatch.setattr(
        komga_client,
        "list_library_ids",
        lambda client=None: {Category.manga: "lib-manga"},
    )
    monkeypatch.setattr(
        komga_client,
        "fetch_series",
        lambda library_id, client=None: [
            komga_client.KomgaSeries(
                id="series-5", library_id="lib-manga", name="Real Push Path", books_count=1, books_read_count=0
            )
        ],
    )
    patch_route = respx.patch("http://komga.local:25600/api/v1/series/series-5/metadata").mock(
        return_value=httpx.Response(204)
    )
    respx.post("http://komga.local:25600/api/v1/libraries/lib-manga/scan").mock(return_value=httpx.Response(202))
    respx.get("http://komga.local:25600/api/v1/series/series-5/books").mock(
        return_value=httpx.Response(200, json={"content": [], "last": True})
    )

    result = sync_komga_library(session)

    assert result["pushed"] == 1
    assert patch_route.called
    assert patch_route.calls.last.request.headers["X-API-Key"] == "test-api-key"


def test_komga_sync_reports_unavailable_server(monkeypatch):
    session = _session()
    monkeypatch.setattr(
        komga_client,
        "list_library_ids",
        lambda client=None: (_ for _ in ()).throw(komga_client.KomgaUnavailable("KOMGA_URL is not configured")),
    )

    result = sync_komga_library(session)
    assert result["error"] == "KOMGA_URL is not configured"


def test_komga_sync_triggers_a_library_scan_before_fetching_series(monkeypatch):
    # So files a Suwayomi download just finished writing get indexed by
    # Komga without waiting on its own internal scan schedule.
    session = _session()
    scans = []
    _patch_komga(
        monkeypatch,
        {Category.manga: "lib-manga", Category.pornhwa: "lib-pornhwa"},
        {"lib-manga": [], "lib-pornhwa": []},
        scans=scans,
    )

    sync_komga_library(session)

    assert sorted(scans) == ["lib-manga", "lib-pornhwa"]


def test_komga_sync_survives_a_failed_scan_trigger(monkeypatch):
    # Triggering the scan is a latency optimization, not a requirement --
    # a failure there must not abort the rest of the sync.
    session = _session()
    session.add(
        Manga(category=Category.manga, title_en="Still Synced", server_folder="Still Synced", mangaupdates_url="")
    )
    session.commit()

    def _raise(library_id, client=None):
        raise komga_client.KomgaUnavailable("scan endpoint unreachable")

    monkeypatch.setattr(komga_client, "trigger_library_scan", _raise)
    series = komga_client.KomgaSeries(
        id="series-10", library_id="lib-manga", name="Still Synced", books_count=1, books_read_count=0
    )
    _patch_komga(monkeypatch, {Category.manga: "lib-manga"}, {"lib-manga": [series]})

    result = sync_komga_library(session)

    assert result["matched"] == 1


def test_authoritative_latest_chapter_defaults_to_mangaupdates_then_mangadex():
    manga = Manga(category=Category.manga, title_en="X", server_folder="X")
    assert manga.authoritative_latest_chapter is None

    manga.mangadex_latest_chapter = 40
    assert manga.authoritative_latest_chapter == 40  # MangaUpdates empty -> falls back

    manga.mu_latest_chapter = 12
    assert manga.authoritative_latest_chapter == 12  # MangaUpdates present -> default priority

    manga.preferred_chapter_source = ChapterSource.mangadex
    assert manga.authoritative_latest_chapter == 40  # explicit override


def test_sync_manga_all_sources_stops_after_mangaupdates_succeeds(monkeypatch):
    session = _session()
    manga = Manga(category=Category.manga, title_en="Some Title", server_folder="Some Title", mangaupdates_url="")
    session.add(manga)
    session.commit()

    monkeypatch.setattr(
        mangaupdates_client,
        "resolve_series",
        lambda *a, **k: (
            mangaupdates_client.MangaUpdatesSeries(
                series_id=1, title="Some Title", url="https://www.mangaupdates.com/series/kljw00c/x", latest_chapter=10
            ),
            [],
        ),
    )
    anilist_calls = []
    mangadex_calls = []
    monkeypatch.setattr(anilist_client, "resolve_series", lambda *a, **k: (anilist_calls.append(1), (None, []))[1])
    monkeypatch.setattr(mangadex_client, "resolve_series", lambda *a, **k: (mangadex_calls.append(1), (None, []))[1])
    monkeypatch.setattr(anilist_client, "search_media", lambda *a, **k: None)

    sync_manga_all_sources(session, manga)

    assert manga.mangaupdates_id == 1
    assert manga.mu_latest_chapter == 10
    assert anilist_calls == []  # MangaUpdates succeeded -> AniList link never attempted
    assert mangadex_calls == []  # ... nor MangaDex


def test_sync_manga_all_sources_tries_mangadex_before_anilist(monkeypatch):
    # MangaDex, like MangaUpdates, tracks real scanlated chapters -- it's
    # tried right after MangaUpdates fails, before AniList (whose own
    # chapter count almost never helps for an ongoing series).
    session = _session()
    manga = Manga(category=Category.manga, title_en="Some Title", server_folder="Some Title", mangaupdates_url="")
    session.add(manga)
    session.commit()

    monkeypatch.setattr(mangaupdates_client, "resolve_series", lambda *a, **k: (None, []))
    mangadex_calls = []

    def _fake_mangadex_resolve(*a, **k):
        mangadex_calls.append(1)
        return (
            mangadex_client.MangaDexManga(
                id="uuid-1", title="Some Title", url="https://mangadex.org/title/uuid-1/x", latest_chapter=42
            ),
            [],
        )

    monkeypatch.setattr(mangadex_client, "resolve_series", _fake_mangadex_resolve)
    anilist_calls = []
    monkeypatch.setattr(anilist_client, "resolve_series", lambda *a, **k: (anilist_calls.append(1), (None, []))[1])
    monkeypatch.setattr(anilist_client, "search_media", lambda *a, **k: None)

    sync_manga_all_sources(session, manga)

    assert mangadex_calls == [1]
    assert manga.mangadex_id == "uuid-1"
    assert manga.mangadex_latest_chapter == 42
    assert manga.authoritative_latest_chapter == 42
    assert anilist_calls == []  # MangaDex already linked -> AniList link never attempted


def test_sync_manga_all_sources_leaves_every_source_for_manual_review_when_all_fail(monkeypatch):
    session = _session()
    manga = Manga(category=Category.manga, title_en="Some Title", server_folder="Some Title", mangaupdates_url="")
    session.add(manga)
    session.commit()

    monkeypatch.setattr(
        mangaupdates_client,
        "resolve_series",
        lambda *a, **k: (None, [mangaupdates_client.MangaUpdatesSearchCandidate(series_id=1, title="X", url="u")]),
    )
    monkeypatch.setattr(anilist_client, "resolve_series", lambda *a, **k: (None, []))
    monkeypatch.setattr(anilist_client, "search_media", lambda *a, **k: None)
    mangadex_calls = []

    def _fake_mangadex_resolve(*a, **k):
        mangadex_calls.append(1)
        return None, [mangadex_client.MangaDexSearchCandidate(id="uuid-2", title="Y", url="u2")]

    monkeypatch.setattr(mangadex_client, "resolve_series", _fake_mangadex_resolve)

    sync_manga_all_sources(session, manga)

    assert manga.needs_manual_match is True
    assert manga.anilist_needs_manual_match is False  # AniList found zero candidates -> nothing to review
    assert mangadex_calls == [1]
    assert manga.mangadex_needs_manual_match is True


def test_sync_all_manga_sources_runs_the_full_cascade_for_every_manga(monkeypatch):
    # Regression: the dashboard's "Tout resynchroniser" and the scheduled
    # job used to only ever call sync_manga_with_mangaupdates -- confirm
    # the bulk entry point now runs the same MangaDex/AniList fallback as
    # the per-manga "Resynchroniser" button.
    session = _session()
    linked = Manga(category=Category.manga, title_en="Already Linked", server_folder="Already Linked", mangaupdates_url="")
    unlinked = Manga(category=Category.manga, title_en="Needs Fallback", server_folder="Needs Fallback", mangaupdates_url="")
    session.add(linked)
    session.add(unlinked)
    session.commit()

    def _fake_mu_resolve(url, title, client=None):
        if title == "Already Linked":
            return (
                mangaupdates_client.MangaUpdatesSeries(
                    series_id=1, title=title, url="https://www.mangaupdates.com/series/kljw00c/x", latest_chapter=10
                ),
                [],
            )
        return None, []

    monkeypatch.setattr(mangaupdates_client, "resolve_series", _fake_mu_resolve)
    mangadex_calls = []

    def _fake_mangadex_resolve(*a, **k):
        mangadex_calls.append(1)
        return (
            mangadex_client.MangaDexManga(
                id="uuid-1", title="Needs Fallback", url="https://mangadex.org/title/uuid-1/x", latest_chapter=7
            ),
            [],
        )

    monkeypatch.setattr(mangadex_client, "resolve_series", _fake_mangadex_resolve)
    monkeypatch.setattr(anilist_client, "resolve_series", lambda *a, **k: (None, []))
    monkeypatch.setattr(anilist_client, "search_media", lambda *a, **k: None)

    count = sync_all_manga_sources(session)

    assert count == 2
    assert linked.mangaupdates_id == 1
    assert mangadex_calls == [1]  # only the manga MangaUpdates failed for
    assert unlinked.mangadex_latest_chapter == 7


def test_search_identify_candidates_aggregates_all_sources_and_tolerates_one_failing(monkeypatch):
    monkeypatch.setattr(
        mangaupdates_client,
        "search_series",
        lambda title, per_page=5, client=None: [
            mangaupdates_client.MangaUpdatesSearchCandidate(
                series_id=1,
                title="MU Hit",
                url="https://www.mangaupdates.com/series/kljw00c/mu-hit",
                cover_url="https://img/mu.jpg",
            )
        ],
    )
    monkeypatch.setattr(
        mangadex_client,
        "search_manga",
        lambda title, limit=5, client=None: (_ for _ in ()).throw(httpx.HTTPError("mangadex down")),
    )
    monkeypatch.setattr(
        anilist_client,
        "search_candidates",
        lambda title, per_page=5, client=None: [
            anilist_client.AniListSearchCandidate(id=42, title="AniList Hit", cover_url="https://img/al.jpg")
        ],
    )

    candidates = search_identify_candidates("Some Title")

    assert [c.source for c in candidates] == ["mangaupdates", "anilist"]
    assert candidates[0].external_id == "1"
    assert candidates[0].title == "MU Hit"
    assert candidates[1].external_id == "42"
    assert candidates[1].source_label == "AniList"


def test_apply_identify_mangaupdates_sets_fields_without_komga_link(monkeypatch):
    session = _session()
    manga = Manga(category=Category.manga, title_en="Some Manga", server_folder="Some Manga")
    session.add(manga)
    session.commit()

    monkeypatch.setattr(
        mangaupdates_client,
        "fetch_series",
        lambda series_id, client=None: mangaupdates_client.MangaUpdatesSeries(
            series_id=999,
            title="Identified Title",
            url="https://www.mangaupdates.com/series/rr0/identified-title",
            status_raw="Complete",
            completed=True,
            latest_chapter=12,
            authors=["Some Author"],
            genres=["Action"],
        ),
    )

    result = apply_identify(session, manga, "mangaupdates", "999")

    assert result.source_label == "MangaUpdates"
    assert result.title == "Identified Title"
    assert result.komga_linked is False
    assert manga.mangaupdates_id == 999
    assert manga.mu_latest_chapter == 12
    assert manga.author == "Some Author"
    assert manga.status == Status.complete


def test_apply_identify_force_overwrites_existing_komga_metadata(monkeypatch):
    """Unlike the routine _push_metadata_to_komga (which only fills gaps),
    confirming an Identify pick is expected to replace fields Komga already
    has -- this app is meant to be the master copy going forward."""
    session = _session()
    manga = Manga(
        category=Category.manga,
        title_en="Linked Manga",
        server_folder="Linked Manga",
        komga_series_id="series-9",
    )
    session.add(manga)
    session.commit()

    monkeypatch.setattr(
        mangaupdates_client,
        "fetch_series",
        lambda series_id, client=None: mangaupdates_client.MangaUpdatesSeries(
            series_id=5,
            title="New Identity",
            url="https://www.mangaupdates.com/series/kljw00c/new-identity",
            description="New description",
            genres=["Comedy"],
        ),
    )
    series = komga_client.KomgaSeries(
        id="series-9",
        library_id="lib-manga",
        name="Linked Manga",
        summary="Stale old summary that should get replaced",
        genres=["Old Genre"],
    )
    monkeypatch.setattr(komga_client, "fetch_series_by_id", lambda series_id, client=None: series)
    updates = []
    monkeypatch.setattr(
        komga_client, "update_metadata", lambda series_id, patch, client=None: updates.append((series_id, patch))
    )

    result = apply_identify(session, manga, "mangaupdates", "5")

    assert result.komga_linked is True
    assert result.komga_pushed == ["résumé", "genres", "lien MangaUpdates"]
    assert updates == [
        (
            "series-9",
            {
                "summary": "New description",
                "genres": ["Comedy"],
                "links": [
                    {
                        "label": "MangaUpdates",
                        "url": "https://www.mangaupdates.com/series/kljw00c/new-identity",
                    }
                ],
            },
        )
    ]


def test_apply_identify_respects_komga_locks_even_when_overwriting(monkeypatch):
    session = _session()
    manga = Manga(
        category=Category.manga,
        title_en="Locked Manga",
        server_folder="Locked Manga",
        komga_series_id="series-7",
    )
    session.add(manga)
    session.commit()

    monkeypatch.setattr(
        mangaupdates_client,
        "fetch_series",
        lambda series_id, client=None: mangaupdates_client.MangaUpdatesSeries(
            series_id=1,
            title="Whatever",
            url="https://www.mangaupdates.com/series/1/whatever",
            description="Should never land",
            genres=["Should never land either"],
        ),
    )
    series = komga_client.KomgaSeries(
        id="series-7",
        library_id="lib-manga",
        name="Locked Manga",
        summary="User-locked summary",
        genres=["User-locked genre"],
        summary_locked=True,
        genres_locked=True,
        tags_locked=True,
        links_locked=True,
        alternate_titles_locked=True,
    )
    monkeypatch.setattr(komga_client, "fetch_series_by_id", lambda series_id, client=None: series)
    updates = []
    monkeypatch.setattr(
        komga_client, "update_metadata", lambda series_id, patch, client=None: updates.append((series_id, patch))
    )

    result = apply_identify(session, manga, "mangaupdates", "1")

    assert result.komga_pushed == []
    assert updates == []


def test_apply_identify_mangadex(monkeypatch):
    session = _session()
    manga = Manga(category=Category.manga, title_en="Dex Manga", server_folder="Dex Manga")
    session.add(manga)
    session.commit()

    monkeypatch.setattr(
        mangadex_client,
        "fetch_manga",
        lambda manga_id, client=None: mangadex_client.MangaDexManga(
            id="uuid-1", title="Dex Identity", url="https://mangadex.org/title/uuid-1/x", latest_chapter=8
        ),
    )

    result = apply_identify(session, manga, "mangadex", "uuid-1")

    assert result.source_label == "MangaDex"
    assert manga.mangadex_id == "uuid-1"
    assert manga.mangadex_latest_chapter == 8


def test_apply_identify_anilist(monkeypatch):
    session = _session()
    manga = Manga(category=Category.manga, title_en="AL Manga", server_folder="AL Manga")
    session.add(manga)
    session.commit()

    monkeypatch.setattr(
        anilist_client,
        "fetch_media_by_id",
        lambda anilist_id, client=None: anilist_client.AniListMedia(
            id=77, title_english="AL Identity", chapters=None
        ),
    )

    result = apply_identify(session, manga, "anilist", "77")

    assert result.source_label == "AniList"
    assert manga.anilist_id == 77
    assert manga.anilist_url == "https://anilist.co/manga/77"


@respx.mock
def test_push_cover_to_komga_uploads_downloaded_image(monkeypatch):
    manga = Manga(
        category=Category.manga,
        title_en="Cover Manga",
        server_folder="Cover Manga",
        cover_url="https://img.example/cover.jpg",
    )
    respx.get("https://img.example/cover.jpg").mock(
        return_value=httpx.Response(200, content=b"fake-image-bytes", headers={"content-type": "image/jpeg"})
    )
    uploads = []
    monkeypatch.setattr(
        komga_client,
        "upload_series_thumbnail",
        lambda series_id, content, content_type, client=None: uploads.append((series_id, content, content_type)),
    )

    pushed = push_cover_to_komga(manga, "series-1", client=None)

    assert pushed is True
    assert uploads == [("series-1", b"fake-image-bytes", "image/jpeg")]


def test_push_cover_to_komga_returns_false_without_cover_url():
    manga = Manga(category=Category.manga, title_en="No Cover", server_folder="No Cover")
    assert push_cover_to_komga(manga, "series-1", client=None) is False


def test_push_authors_to_komga_replaces_writer_and_penciller_roles_only(monkeypatch):
    manga = Manga(
        category=Category.manga,
        title_en="Author Manga",
        server_folder="Author Manga",
        author="New Author",
        artist="New Artist",
    )
    book_unlocked = komga_client.KomgaBook(
        id="book-1",
        authors=[{"name": "Old Writer", "role": "writer"}, {"name": "Some Translator", "role": "translator"}],
    )
    book_locked = komga_client.KomgaBook(id="book-2", authors=[], authors_locked=True)
    monkeypatch.setattr(komga_client, "fetch_books", lambda series_id, client=None: [book_unlocked, book_locked])
    updates = []
    monkeypatch.setattr(
        komga_client, "update_book_metadata", lambda book_id, patch, client=None: updates.append((book_id, patch))
    )

    updated_count = push_authors_to_komga(manga, "series-1", client=None)

    assert updated_count == 1
    assert updates == [
        (
            "book-1",
            {
                "authors": [
                    {"name": "Some Translator", "role": "translator"},
                    {"name": "New Author", "role": "writer"},
                    {"name": "New Artist", "role": "penciller"},
                ]
            },
        )
    ]


@respx.mock
def test_apply_identify_pushes_cover_and_authors_to_komga(monkeypatch):
    session = _session()
    manga = Manga(
        category=Category.manga,
        title_en="Full Push Manga",
        server_folder="Full Push Manga",
        komga_series_id="series-3",
    )
    session.add(manga)
    session.commit()

    monkeypatch.setattr(
        mangaupdates_client,
        "fetch_series",
        lambda series_id, client=None: mangaupdates_client.MangaUpdatesSeries(
            series_id=2,
            title="Full Identity",
            url="https://www.mangaupdates.com/series/2/full-identity",
            cover_url="https://img.example/full-cover.jpg",
            authors=["Some Author"],
            artists=["Some Artist"],
        ),
    )
    series = komga_client.KomgaSeries(id="series-3", library_id="lib-manga", name="Full Push Manga")
    monkeypatch.setattr(komga_client, "fetch_series_by_id", lambda series_id, client=None: series)
    monkeypatch.setattr(komga_client, "update_metadata", lambda series_id, patch, client=None: None)

    respx.get("https://img.example/full-cover.jpg").mock(
        return_value=httpx.Response(200, content=b"cover-bytes", headers={"content-type": "image/jpeg"})
    )
    uploads = []
    monkeypatch.setattr(
        komga_client,
        "upload_series_thumbnail",
        lambda series_id, content, content_type, client=None: uploads.append(series_id),
    )
    book = komga_client.KomgaBook(id="book-9", authors=[])
    monkeypatch.setattr(komga_client, "fetch_books", lambda series_id, client=None: [book])
    book_updates = []
    monkeypatch.setattr(
        komga_client, "update_book_metadata", lambda book_id, patch, client=None: book_updates.append((book_id, patch))
    )

    result = apply_identify(session, manga, "mangaupdates", "2")

    assert "couverture" in result.komga_pushed
    assert any("auteur/artiste" in p for p in result.komga_pushed)
    assert uploads == ["series-3"]
    assert book_updates == [
        (
            "book-9",
            {"authors": [{"name": "Some Author", "role": "writer"}, {"name": "Some Artist", "role": "penciller"}]},
        )
    ]


def test_komga_sync_stores_komga_side_identification(monkeypatch):
    session = _session()
    session.add(Manga(category=Category.manga, title_en="A Fantasy Lazy Life", server_folder="A Fantasy Lazy Life"))
    session.commit()

    series = komga_client.KomgaSeries(
        id="0RHPX6TK8B7H9",
        library_id="lib-manga",
        name="A Fantasy Lazy Life",
        url="/data/Manga/A Fantasy Lazy Life",
        books_count=17,
        mangaupdates_url="https://www.mangaupdates.com/series/kljw00c/a-fantasy-lazy-life",
        links_locked=True,
    )
    _patch_komga(monkeypatch, {Category.manga: "lib-manga"}, {"lib-manga": [series]}, updates=[])

    sync_komga_library(session)

    manga = session.exec(select(Manga)).one()
    assert manga.komga_series_id == "0RHPX6TK8B7H9"
    assert manga.komga_series_name == "A Fantasy Lazy Life"
    assert manga.komga_library_name == "Manga"
    assert manga.komga_folder_path == "/data/Manga/A Fantasy Lazy Life"
    assert manga.komga_mangaupdates_url == "https://www.mangaupdates.com/series/kljw00c/a-fantasy-lazy-life"
    assert manga.komga_links_locked is True
    assert manga.komga_match_method == "dossier"
    assert manga.komga_synced_at is not None


def test_komga_sync_replaces_a_different_mangaupdates_link(monkeypatch):
    # The original bug: the routine sync only ever added a MangaUpdates link
    # when Komga had none, so a link corrected here (or a wrong one set by
    # komf) never reached Komga.
    session = _session()
    session.add(
        Manga(
            category=Category.manga,
            title_en="Linked Title",
            server_folder="Linked Title",
            mangaupdates_url="https://www.mangaupdates.com/series/kljw00c/correct",
            komga_series_id="series-20",
        )
    )
    session.commit()

    updates = []
    series = komga_client.KomgaSeries(
        id="series-20",
        library_id="lib-manga",
        name="Linked Title",
        mangaupdates_url="https://www.mangaupdates.com/series/aaaaaaa/wrong",
        raw_links=[
            {"label": "Manga Updates", "url": "https://www.mangaupdates.com/series/aaaaaaa/wrong"},
            {"label": "Other", "url": "https://example.com"},
        ],
    )
    _patch_komga(monkeypatch, {Category.manga: "lib-manga"}, {"lib-manga": [series]}, updates=updates)

    sync_komga_library(session)

    assert len(updates) == 1
    assert updates[0][1]["links"] == [
        {"label": "Other", "url": "https://example.com"},
        {"label": "MangaUpdates", "url": "https://www.mangaupdates.com/series/kljw00c/correct"},
    ]
    manga = session.exec(select(Manga)).one()
    assert manga.komga_mangaupdates_url == "https://www.mangaupdates.com/series/kljw00c/correct"
    assert manga.komga_mangaupdates_status == "same"


def test_komga_sync_leaves_an_equivalent_mangaupdates_link_alone(monkeypatch):
    session = _session()
    session.add(
        Manga(
            category=Category.manga,
            title_en="Same Link",
            server_folder="Same Link",
            mangaupdates_url="https://www.mangaupdates.com/series/kljw00c/same-link",
        )
    )
    session.commit()

    updates = []
    series = komga_client.KomgaSeries(
        id="series-21",
        library_id="lib-manga",
        name="Same Link",
        mangaupdates_url="https://www.mangaupdates.com/series/kljw00c",
        raw_links=[{"label": "MangaUpdates", "url": "https://www.mangaupdates.com/series/kljw00c"}],
    )
    _patch_komga(monkeypatch, {Category.manga: "lib-manga"}, {"lib-manga": [series]}, updates=updates)

    sync_komga_library(session)

    assert updates == []


def test_komga_sync_respects_a_locked_links_field(monkeypatch):
    session = _session()
    session.add(
        Manga(
            category=Category.manga,
            title_en="Locked Links",
            server_folder="Locked Links",
            mangaupdates_url="https://www.mangaupdates.com/series/kljw00c/locked",
        )
    )
    session.commit()

    updates = []
    series = komga_client.KomgaSeries(id="series-22", library_id="lib-manga", name="Locked Links", links_locked=True)
    _patch_komga(monkeypatch, {Category.manga: "lib-manga"}, {"lib-manga": [series]}, updates=updates)

    sync_komga_library(session)

    assert updates == []
    manga = session.exec(select(Manga)).one()
    assert manga.komga_links_locked is True
    assert manga.komga_mangaupdates_status == "missing_komga"


def test_komga_sync_retries_field_by_field_when_komga_rejects_the_patch(monkeypatch):
    session = _session()
    manga = Manga(
        category=Category.manga,
        title_en="Rejected",
        server_folder="Rejected",
        mangaupdates_url="https://www.mangaupdates.com/series/kljw00c/rejected",
        description="desc",
    )
    session.add(manga)
    session.commit()

    sent = []

    def _update(series_id, patch, client=None):
        if "summary" in patch:
            raise komga_client.KomgaUnavailable("400 Bad Request")
        sent.append(patch)

    series = komga_client.KomgaSeries(id="series-23", library_id="lib-manga", name="Rejected")
    _patch_komga(monkeypatch, {Category.manga: "lib-manga"}, {"lib-manga": [series]})
    monkeypatch.setattr(komga_client, "update_metadata", _update)

    result = sync_komga_library(session)

    assert result["pushed"] == 1
    assert sent == [{"links": [{"label": "MangaUpdates", "url": "https://www.mangaupdates.com/series/kljw00c/rejected"}]}]
    manga = session.exec(select(Manga)).one()
    assert manga.komga_sync_error == "Komga a refusé : résumé"
    assert manga.komga_mangaupdates_url == "https://www.mangaupdates.com/series/kljw00c/rejected"


def test_komga_sync_prefers_the_stored_series_id(monkeypatch):
    # Two Komga series with near-identical names: without the stored ID,
    # fuzzy matching could pair the manga with either one.
    session = _session()
    session.add(
        Manga(
            category=Category.manga,
            title_en="Lazy Life",
            server_folder="Lazy Life",
            komga_series_id="series-right",
        )
    )
    session.commit()

    wrong = komga_client.KomgaSeries(id="series-wrong", library_id="lib-manga", name="Lazy Life", books_count=1)
    right = komga_client.KomgaSeries(id="series-right", library_id="lib-manga", name="Lazy Life (Light Novel)", books_count=9)
    _patch_komga(monkeypatch, {Category.manga: "lib-manga"}, {"lib-manga": [wrong, right]}, updates=[])

    result = sync_komga_library(session)

    assert result["matched"] == 1
    assert result["unmatched"] == 1
    manga = session.exec(select(Manga)).one()
    assert manga.komga_series_id == "series-right"
    assert manga.komga_books_count == 9
    assert manga.komga_match_method == "id"


def test_komga_sync_looks_up_a_pinned_series_outside_the_listed_libraries(monkeypatch):
    session = _session()
    session.add(
        Manga(
            category=Category.manga,
            title_en="Pinned",
            server_folder="Pinned",
            komga_series_id="series-elsewhere",
            komga_id_pinned=True,
            komga_match_method="manuel",
        )
    )
    session.commit()

    _patch_komga(monkeypatch, {Category.manga: "lib-manga"}, {"lib-manga": []}, updates=[])
    monkeypatch.setattr(
        komga_client,
        "fetch_series_by_id",
        lambda series_id, client=None: komga_client.KomgaSeries(
            id=series_id, library_id="lib-other", name="Pinned", books_count=4
        ),
    )
    monkeypatch.setattr(komga_client, "fetch_library_name", lambda library_id, client=None: "Hentai")

    result = sync_komga_library(session)

    assert result["matched"] == 1
    manga = session.exec(select(Manga)).one()
    assert manga.komga_series_id == "series-elsewhere"
    assert manga.komga_library_name == "Hentai"
    assert manga.komga_books_count == 4
    assert manga.komga_match_method == "manuel"


def test_komga_sync_rematches_an_unpinned_manga_whose_series_vanished(monkeypatch):
    # Komga re-creates a series under a new ID when its folder is re-added.
    session = _session()
    session.add(Manga(category=Category.manga, title_en="Moved", server_folder="Moved", komga_series_id="old-id"))
    session.commit()

    def _missing(series_id, client=None):
        raise komga_client.KomgaUnavailable("404 Not Found")

    series = komga_client.KomgaSeries(id="new-id", library_id="lib-manga", name="Moved")
    _patch_komga(monkeypatch, {Category.manga: "lib-manga"}, {"lib-manga": [series]}, updates=[])
    monkeypatch.setattr(komga_client, "fetch_series_by_id", _missing)

    sync_komga_library(session)

    manga = session.exec(select(Manga)).one()
    assert manga.komga_series_id == "new-id"
    assert manga.komga_sync_error is None


def test_komga_sync_never_links_two_series_to_the_same_manga(monkeypatch):
    session = _session()
    session.add(Manga(category=Category.manga, title_en="Twin", server_folder="Twin"))
    session.commit()

    first = komga_client.KomgaSeries(id="series-a", library_id="lib-manga", name="Twin")
    second = komga_client.KomgaSeries(id="series-b", library_id="lib-manga", name="Twin!")
    _patch_komga(monkeypatch, {Category.manga: "lib-manga"}, {"lib-manga": [first, second]}, updates=[])

    result = sync_komga_library(session)

    assert result["matched"] == 1
    assert result["unmatched"] == 1
    assert session.exec(select(Manga)).one().komga_series_id == "series-a"


def test_link_new_komga_series_only_touches_unlinked_series_and_mangas(monkeypatch):
    from app.services.sync_service import link_new_komga_series

    session = _session()
    session.add(
        Manga(category=Category.manga, title_en="Old One", server_folder="Old One", komga_series_id="series-old",
              komga_books_count=1)
    )
    session.add(
        Manga(
            category=Category.manga,
            title_en="Fresh One",
            server_folder="Fresh One",
            mangaupdates_url="https://www.mangaupdates.com/series/kljw00c/fresh-one",
        )
    )
    session.commit()

    updates = []
    old = komga_client.KomgaSeries(id="series-old", library_id="lib-manga", name="Old One", books_count=99)
    fresh = komga_client.KomgaSeries(id="series-fresh", library_id="lib-manga", name="Fresh One", books_count=3)
    _patch_komga(monkeypatch, {Category.manga: "lib-manga"}, {"lib-manga": [old, fresh]}, updates=updates)

    result = link_new_komga_series(session)

    assert result == {"matched": 1, "unmatched": 0, "pushed": 1}
    by_title = {m.title_en: m for m in session.exec(select(Manga)).all()}
    assert by_title["Fresh One"].komga_series_id == "series-fresh"
    assert by_title["Fresh One"].komga_match_method == "dossier"
    # Already-linked series is skipped entirely: no progress refresh, no push.
    assert by_title["Old One"].komga_books_count == 1
    assert [series_id for series_id, _patch in updates] == ["series-fresh"]


@respx.mock
def test_komga_sync_pushes_our_cover_when_komga_has_no_poster(monkeypatch):
    # The reported bug: covers were only ever sent by "Identifier", never by
    # the routine sync, so a webtoon kept Komga's first-page fallback.
    session = _session()
    session.add(
        Manga(
            category=Category.manga,
            title_en="Erreur de destinataire",
            server_folder="Erreur de destinataire",
            cover_url="https://cdn.mangaupdates.com/image/i1.jpg",
        )
    )
    session.commit()
    respx.get("https://cdn.mangaupdates.com/image/i1.jpg").mock(
        return_value=httpx.Response(200, content=b"img", headers={"content-type": "image/jpeg"})
    )

    uploads = []
    series = komga_client.KomgaSeries(id="0RS17MPWXA9VH", library_id="lib-manga", name="Erreur de destinataire")
    _patch_komga(monkeypatch, {Category.manga: "lib-manga"}, {"lib-manga": [series]}, updates=[], uploads=uploads)

    result = sync_komga_library(session)

    assert result["pushed"] == 1
    assert uploads == [("0RS17MPWXA9VH", b"img", "image/jpeg")]
    manga = session.exec(select(Manga)).one()
    assert manga.komga_cover_pushed_url == "https://cdn.mangaupdates.com/image/i1.jpg"
    assert manga.komga_cover_kept is False

    # Handled once: the next run doesn't upload it again.
    sync_komga_library(session)
    assert len(uploads) == 1


def test_komga_sync_keeps_a_poster_chosen_in_komga(monkeypatch):
    session = _session()
    session.add(
        Manga(category=Category.manga, title_en="Has Poster", server_folder="Has Poster", cover_url="https://x/c.jpg")
    )
    session.commit()

    uploads = []
    series = komga_client.KomgaSeries(id="series-30", library_id="lib-manga", name="Has Poster")
    _patch_komga(
        monkeypatch,
        {Category.manga: "lib-manga"},
        {"lib-manga": [series]},
        updates=[],
        uploads=uploads,
        thumbnails={"series-30": [{"id": "t1", "type": "SIDECAR", "selected": True}]},
    )

    sync_komga_library(session)

    assert uploads == []
    manga = session.exec(select(Manga)).one()
    assert manga.komga_cover_kept is True


@respx.mock
def test_cover_download_failure_is_shown_in_the_komga_box(monkeypatch):
    session = _session()
    session.add(
        Manga(category=Category.manga, title_en="Blocked", server_folder="Blocked", cover_url="https://cdn.example/c.jpg")
    )
    session.commit()
    respx.get("https://cdn.example/c.jpg").mock(return_value=httpx.Response(403))

    series = komga_client.KomgaSeries(id="series-31", library_id="lib-manga", name="Blocked")
    _patch_komga(monkeypatch, {Category.manga: "lib-manga"}, {"lib-manga": [series]}, updates=[], uploads=[])

    sync_komga_library(session)

    manga = session.exec(select(Manga)).one()
    assert manga.komga_sync_error.startswith("Couverture : téléchargement impossible")
    assert manga.komga_cover_pushed_url is None


def test_komga_sync_does_not_resend_tags_komga_stored_lowercased(monkeypatch):
    # Komga lowercases tags; the old case-sensitive comparison re-sent the
    # Suwayomi tags of every series on every run ("419 enrichi(s)" each hour).
    session = _session()
    manga = Manga(category=Category.manga, title_en="Lowercased", server_folder="Lowercased")
    manga.suwayomi_categories = ["Terminé"]
    session.add(manga)
    session.commit()

    updates = []
    series = komga_client.KomgaSeries(
        id="series-40", library_id="lib-manga", name="Lowercased", tags=["0-suwayomi: terminé", "romance"]
    )
    _patch_komga(monkeypatch, {Category.manga: "lib-manga"}, {"lib-manga": [series]}, updates=updates)

    result = sync_komga_library(session)

    assert updates == []
    assert result["pushed"] == 0


def _volume_series(books_count=17):
    return komga_client.KomgaSeries(id="series-v", library_id="lib-manga", name="A Fantasy Lazy Life", books_count=books_count)


def _fantasy_books():
    names = ["Chapitre 1", "Chapitre 2", "Chapitre 3"] + [f"Volume {n}" for n in range(4, 18)]
    return [komga_client.KomgaBook(id=f"b{i}", name=n) for i, n in enumerate(names)]


def test_komga_sync_detects_a_volume_based_manga_from_its_book_titles(monkeypatch):
    session = _session()
    session.add(
        Manga(
            title_en="A Fantasy Lazy Life",
            server_folder="A Fantasy Lazy Life",
            suwayomi_chapter_count=17,
            mu_latest_chapter=85,
            mu_latest_volume=26,
        )
    )
    session.commit()
    _patch_komga(
        monkeypatch, {Category.manga: "lib-manga"}, {"lib-manga": [_volume_series()]}, books={"series-v": _fantasy_books()}
    )

    sync_komga_library(session)

    manga = session.exec(select(Manga)).one()
    assert manga.reading_unit == ReadingUnit.volumes
    assert not manga.reading_unit_pinned
    assert manga.authoritative_latest_chapter == 26
    assert manga.chapters_behind == 9


def test_komga_sync_never_overrides_a_unit_set_by_hand(monkeypatch):
    session = _session()
    session.add(
        Manga(
            title_en="A Fantasy Lazy Life",
            server_folder="A Fantasy Lazy Life",
            reading_unit=ReadingUnit.chapters,
            reading_unit_pinned=True,
        )
    )
    session.commit()
    _patch_komga(
        monkeypatch, {Category.manga: "lib-manga"}, {"lib-manga": [_volume_series()]}, books={"series-v": _fantasy_books()}
    )

    sync_komga_library(session)

    assert session.exec(select(Manga)).one().reading_unit == ReadingUnit.chapters


def test_komga_sync_skips_book_listing_when_unit_known_and_no_new_books(monkeypatch):
    session = _session()
    session.add(
        Manga(
            title_en="A Fantasy Lazy Life",
            server_folder="A Fantasy Lazy Life",
            komga_series_id="series-v",
            komga_books_count=17,
            reading_unit=ReadingUnit.volumes,
        )
    )
    session.commit()
    calls = []
    _patch_komga(monkeypatch, {Category.manga: "lib-manga"}, {"lib-manga": [_volume_series()]}, books={})
    monkeypatch.setattr(komga_client, "fetch_books", lambda series_id, client=None: calls.append(series_id) or [])

    sync_komga_library(session)

    assert calls == []


@respx.mock
def test_mangaupdates_sync_falls_back_to_latest_release_volume_for_volume_mangas():
    session = _session()
    manga = Manga(
        title_en="Vol Manga",
        server_folder="Vol Manga",
        mangaupdates_url="https://www.mangaupdates.com/series/kljw00c/vol-manga",
        reading_unit=ReadingUnit.volumes,
    )
    session.add(manga)
    session.commit()
    respx.get("https://api.mangaupdates.com/v1/series/44838842124").mock(
        return_value=httpx.Response(
            200,
            json={"series_id": 44838842124, "title": "Vol Manga", "status": "", "latest_chapter": 81, "completed": False},
        )
    )
    respx.post("https://api.mangaupdates.com/v1/releases/search").mock(
        return_value=httpx.Response(200, json={"results": [{"record": {"volume": "20", "chapter": "81"}}]})
    )

    sync_manga_with_mangaupdates(session, manga)

    assert manga.mu_latest_chapter == 81
    assert manga.mu_latest_volume == 20
    assert manga.authoritative_latest_chapter == 20


@respx.mock
def test_suwayomi_sync_flags_new_mangas_for_review_and_detects_volumes(monkeypatch):
    session = _session()
    monkeypatch.setattr(
        suwayomi_client,
        "fetch_library",
        lambda client=None: [suwayomi_client.SuwayomiManga(id=20, title="Volume Title", download_count=3)],
    )
    calls = []

    def _names(manga_id, client=None):
        calls.append(manga_id)
        return ["Tome 1", "Tome 2", "Tome 3"]

    monkeypatch.setattr(suwayomi_client, "fetch_chapter_names", _names)
    respx.post("https://api.mangaupdates.com/v1/series/search").mock(
        return_value=httpx.Response(200, json={"results": []})
    )

    sync_suwayomi_library(session)

    manga = session.exec(select(Manga)).one()
    assert manga.suwayomi_review_pending is True
    assert manga.reading_unit == ReadingUnit.volumes
    assert manga.reading_unit_detected_by == "suwayomi"
    assert not manga.reading_unit_pinned
    assert calls == [20]

    # Nothing new downloaded: no extra Suwayomi call on the next sync.
    sync_suwayomi_library(session)
    assert calls == [20]


def test_suwayomi_sync_redetects_unit_on_new_downloads_but_never_overrides_a_pinned_one(monkeypatch):
    session = _session()
    session.add(
        Manga(
            category=Category.manga,
            title_en="Chapter Title",
            server_folder="Chapter Title",
            suwayomi_chapter_count=2,
            reading_unit=ReadingUnit.volumes,
            reading_unit_detected_by="komga",
        )
    )
    session.add(
        Manga(
            category=Category.manga,
            title_en="Pinned Title",
            server_folder="Pinned Title",
            reading_unit=ReadingUnit.volumes,
            reading_unit_pinned=True,
        )
    )
    session.commit()
    monkeypatch.setattr(
        suwayomi_client,
        "fetch_library",
        lambda client=None: [
            suwayomi_client.SuwayomiManga(id=30, title="Chapter Title", download_count=2),
            suwayomi_client.SuwayomiManga(id=31, title="Pinned Title", download_count=8),
        ],
    )
    monkeypatch.setattr(
        suwayomi_client, "fetch_chapter_names", lambda manga_id, client=None: ["Chapter 1", "Chapter 2"]
    )

    sync_suwayomi_library(session)

    mangas = {m.title_en: m for m in session.exec(select(Manga)).all()}
    # Komga's guess is replaced by Suwayomi's, even with no new download.
    assert mangas["Chapter Title"].reading_unit == ReadingUnit.chapters
    assert mangas["Chapter Title"].reading_unit_detected_by == "suwayomi"
    assert mangas["Chapter Title"].suwayomi_review_pending is None
    assert mangas["Pinned Title"].reading_unit == ReadingUnit.volumes


def test_suwayomi_chapter_names_query(monkeypatch):
    monkeypatch.setattr(settings, "suwayomi_url", "http://suwayomi.local")
    with respx.mock:
        route = respx.post("http://suwayomi.local/api/graphql").mock(
            return_value=httpx.Response(
                200, json={"data": {"chapters": {"nodes": [{"name": "Vol.1 Ch.1"}, {"name": None}]}}}
            )
        )
        assert suwayomi_client.fetch_chapter_names(7) == ["Vol.1 Ch.1", ""]
        assert b'"mangaId":7' in route.calls.last.request.content


@respx.mock
def test_fetch_categories_keeps_suwayomi_order_and_skips_default(monkeypatch):
    monkeypatch.setattr(settings, "suwayomi_url", "http://suwayomi.local:4567")
    respx.post("http://suwayomi.local:4567/api/graphql").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "categories": {
                        "nodes": [
                            {"id": 0, "name": "Default", "order": 0},
                            {"id": 3, "name": "Terminé", "order": 5},
                            {"id": 1, "name": "À suivre", "order": 1},
                            {"id": 2, "name": "En pause", "order": 2},
                        ]
                    }
                }
            },
        )
    )

    assert suwayomi_client.fetch_categories() == ["À suivre", "En pause", "Terminé"]


def test_suwayomi_sync_stores_category_list_in_order(monkeypatch):
    from app.models import SuwayomiCategory

    session = _session()
    monkeypatch.setattr(suwayomi_client, "fetch_library", lambda client=None: [])
    monkeypatch.setattr(suwayomi_client, "fetch_categories", lambda client=None: ["À suivre", "En pause"])
    sync_suwayomi_library(session)
    monkeypatch.setattr(suwayomi_client, "fetch_categories", lambda client=None: ["En pause", "Abandonné"])
    sync_suwayomi_library(session)

    rows = session.exec(select(SuwayomiCategory).order_by(SuwayomiCategory.position)).all()
    assert [r.name for r in rows] == ["En pause", "Abandonné"]


def test_suwayomi_sync_keeps_category_list_when_fetch_fails(monkeypatch):
    from app.models import SuwayomiCategory

    session = _session()
    monkeypatch.setattr(suwayomi_client, "fetch_library", lambda client=None: [])
    monkeypatch.setattr(suwayomi_client, "fetch_categories", lambda client=None: ["À suivre"])
    sync_suwayomi_library(session)

    def _raise(client=None):
        raise suwayomi_client.SuwayomiUnavailable("down")

    monkeypatch.setattr(suwayomi_client, "fetch_categories", _raise)
    sync_suwayomi_library(session)

    assert [r.name for r in session.exec(select(SuwayomiCategory)).all()] == ["À suivre"]
