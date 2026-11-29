import os

os.environ["ENABLE_SCHEDULER"] = "false"

import json
from datetime import datetime, timezone

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy import create_engine as sa_create_engine, inspect, text
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app import database
from app.config import settings
from app.database import get_session
from app.main import app
from app.models import SuwayomiExtension, SuwayomiSource
from app.services import jobs, suwayomi_client, suwayomi_extensions
from app.services.suwayomi_client import SuwayomiExtensionInfo, SuwayomiSourceInfo, SuwayomiUnavailable

SUWAYOMI = "http://suwayomi.local:4567"


def _node(pkg, name, sources, **extra):
    node = {
        "pkgName": pkg,
        "name": name,
        "lang": "fr",
        "versionName": "1.6.3",
        "versionCode": 3,
        "isNsfw": False,
        "isObsolete": False,
        "hasUpdate": False,
        "iconUrl": f"/api/v1/extension/icon/{pkg}.apk",
        "source": {"nodes": sources},
    }
    node.update(extra)
    return node


@respx.mock
def test_fetch_installed_extensions_parses_extensions_and_sources(monkeypatch):
    monkeypatch.setattr(settings, "suwayomi_url", SUWAYOMI + "/")
    route = respx.post(f"{SUWAYOMI}/api/graphql").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "extensions": {
                        "nodes": [
                            _node(
                                "ext.fr.animesama",
                                "AnimeSama",
                                [{"id": "1234567890123456789", "name": "AnimeSama", "displayName": "AnimeSama (FR)", "lang": "fr", "isNsfw": False}],
                            ),
                            _node("ext.fr.harmony", "Harmony-Scan", [], isNsfw=True, isObsolete=True),
                        ]
                    }
                }
            },
        )
    )

    result = suwayomi_client.fetch_installed_extensions()

    sent = json.loads(route.calls.last.request.content)
    assert "isInstalled: true" in sent["query"]
    assert [e.pkg_name for e in result] == ["ext.fr.animesama", "ext.fr.harmony"]
    anime = result[0]
    assert anime.icon_url == f"{SUWAYOMI}/api/v1/extension/icon/ext.fr.animesama.apk"
    assert anime.sources[0].id == "1234567890123456789"
    assert anime.sources[0].display_name == "AnimeSama (FR)"
    assert result[1].is_nsfw and result[1].is_obsolete


@respx.mock
def test_fetch_installed_extensions_surfaces_graphql_errors(monkeypatch):
    monkeypatch.setattr(settings, "suwayomi_url", SUWAYOMI)
    respx.post(f"{SUWAYOMI}/api/graphql").mock(return_value=httpx.Response(200, json={"errors": [{"message": "boom"}]}))
    with pytest.raises(SuwayomiUnavailable):
        suwayomi_client.fetch_installed_extensions()


def _ext(pkg, name, source_ids=()):
    return SuwayomiExtensionInfo(
        pkg_name=pkg,
        name=name,
        lang="fr",
        version_name="1.0",
        sources=[SuwayomiSourceInfo(id=sid, name=f"{name} {sid}") for sid in source_ids],
    )


@pytest.fixture()
def db():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as session:
        yield session


def test_apply_extensions_adds_then_soft_deactivates_and_reactivates(db):
    t1 = datetime(2026, 11, 1, tzinfo=timezone.utc)
    counts = suwayomi_extensions.apply_extensions(db, [_ext("a", "A", ["1"]), _ext("b", "B", ["2", "3"])], now=t1)
    assert counts == {"active": 2, "added": 2, "reactivated": 0, "deactivated": 0, "sources": 3}

    # "b" uninstalled in Suwayomi: flagged inactive with its sources.
    t2 = datetime(2026, 11, 2, tzinfo=timezone.utc)
    counts = suwayomi_extensions.apply_extensions(db, [_ext("a", "A v2", ["1"])], now=t2)
    assert counts["deactivated"] == 1 and counts["added"] == 0

    rows = {e.pkg_name: e for e in db.exec(select(SuwayomiExtension)).all()}
    assert set(rows) == {"a", "b"}, "nothing is ever deleted"
    assert rows["a"].is_active and rows["a"].name == "A v2"
    assert rows["b"].is_active is False
    assert rows["b"].deactivated_at.replace(tzinfo=timezone.utc) == t2
    assert rows["b"].first_seen_at.replace(tzinfo=timezone.utc) == t1
    sources = {s.source_id: s for s in db.exec(select(SuwayomiSource)).all()}
    assert set(sources) == {"1", "2", "3"}
    assert sources["1"].is_active and not sources["2"].is_active and not sources["3"].is_active

    # Reinstalled: same row comes back active, first_seen kept.
    t3 = datetime(2026, 11, 3, tzinfo=timezone.utc)
    counts = suwayomi_extensions.apply_extensions(db, [_ext("a", "A", ["1"]), _ext("b", "B", ["2"])], now=t3)
    assert counts["reactivated"] == 1 and counts["added"] == 0
    b = db.exec(select(SuwayomiExtension).where(SuwayomiExtension.pkg_name == "b")).one()
    assert b.is_active and b.deactivated_at is None
    assert b.first_seen_at.replace(tzinfo=timezone.utc) == t1
    assert db.exec(select(SuwayomiSource).where(SuwayomiSource.source_id == "2")).one().is_active
    assert not db.exec(select(SuwayomiSource).where(SuwayomiSource.source_id == "3")).one().is_active


def test_sync_refuses_to_deactivate_everything_on_empty_answer(db, monkeypatch):
    suwayomi_extensions.apply_extensions(db, [_ext("a", "A", ["1"])])
    monkeypatch.setattr(suwayomi_client, "fetch_installed_extensions", lambda: [])
    with pytest.raises(SuwayomiUnavailable):
        suwayomi_extensions.sync_suwayomi_extensions(db)
    assert db.exec(select(SuwayomiExtension)).one().is_active


def test_sync_does_not_touch_db_when_suwayomi_is_down(db, monkeypatch):
    suwayomi_extensions.apply_extensions(db, [_ext("a", "A", ["1"])])

    def _down():
        raise SuwayomiUnavailable("down")

    monkeypatch.setattr(suwayomi_client, "fetch_installed_extensions", _down)
    with pytest.raises(SuwayomiUnavailable):
        suwayomi_extensions.sync_suwayomi_extensions(db)
    assert db.exec(select(SuwayomiExtension)).one().is_active


def test_job_is_registered_daily_with_manual_run():
    job = jobs.get("suwayomi_extensions_sync")
    assert job is not None
    assert job.default_interval_minutes() == 1440
    assert job.page_url == "/suwayomi/extensions"


def test_extensions_page_menu_and_listing(db):
    suwayomi_extensions.apply_extensions(db, [_ext("ext.fr.a", "AnimeSama", ["1"]), _ext("ext.fr.b", "Ortega Scans", ["2"])])
    suwayomi_extensions.apply_extensions(db, [_ext("ext.fr.a", "AnimeSama", ["1"])])

    def _override():
        yield db

    previous = app.dependency_overrides.get(get_session)
    app.dependency_overrides[get_session] = _override
    try:
        with TestClient(app) as client:
            resp = client.get("/suwayomi/extensions")
            assert resp.status_code == 200
            assert "AnimeSama" in resp.text and "Ortega Scans" in resp.text
            assert "Inactive" in resp.text
            assert 'href="/suwayomi/extensions"' in resp.text  # sidebar entry
            assert 'href="/suwayomi/extensions"' in client.get("/config").text
            assert "/jobs/suwayomi_extensions_sync/run" in client.get("/jobs").text
    finally:
        if previous is None:
            app.dependency_overrides.pop(get_session, None)
        else:
            app.dependency_overrides[get_session] = previous


def test_extension_tables_are_created_on_existing_database(monkeypatch, tmp_path):
    engine = sa_create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE manga (id INTEGER PRIMARY KEY, category VARCHAR, title_en VARCHAR, server_folder VARCHAR)"))
        conn.execute(text("INSERT INTO manga (category, title_en, server_folder) VALUES ('manga', 'Old', 'Old')"))
    monkeypatch.setattr(database, "engine", engine)

    database.init_db()

    tables = set(inspect(engine).get_table_names())
    assert {"suwayomi_extension", "suwayomi_source"} <= tables
    with engine.connect() as conn:
        assert conn.execute(text("SELECT title_en FROM manga")).scalar_one() == "Old"


@respx.mock
def test_fetch_library_reads_source_id(monkeypatch):
    monkeypatch.setattr(settings, "suwayomi_url", SUWAYOMI)
    route = respx.post(f"{SUWAYOMI}/api/graphql").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "mangas": {
                        "totalCount": 1,
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                        "nodes": [{"id": 7, "title": "T", "sourceId": "8598370605081191622", "downloadCount": 3}],
                    }
                }
            },
        )
    )
    [entry] = suwayomi_client.fetch_library()
    assert "sourceId" in json.loads(route.calls.last.request.content)["query"]
    assert entry.source_id == "8598370605081191622"


def test_suwayomi_sync_stores_source_on_matched_and_created_manga(db, monkeypatch):
    from app.models import Category, Manga
    from app.services import sync_service

    db.add(Manga(category=Category.manga, title_en="Existing", server_folder="Existing", mangaupdates_url="x"))
    db.commit()
    monkeypatch.setattr(
        suwayomi_client,
        "fetch_library",
        lambda client=None: [
            suwayomi_client.SuwayomiManga(id=1, title="Existing", source_id="111"),
            suwayomi_client.SuwayomiManga(id=2, title="Totally New Title", source_id="222"),
        ],
    )
    monkeypatch.setattr(sync_service, "sync_manga_with_mangaupdates", lambda *a, **k: None)

    sync_service.sync_suwayomi_library(db)

    by_title = {m.title_en: m for m in db.exec(select(Manga)).all()}
    assert by_title["Existing"].suwayomi_source_id == "111"
    assert by_title["Totally New Title"].suwayomi_source_id == "222"


def test_detail_page_shows_extension(db):
    from app.models import Category, Manga

    suwayomi_extensions.apply_extensions(db, [_ext("ext.fr.ortega", "Ortega Scans", ["8598"])])
    manga = Manga(category=Category.manga, title_en="Some Manga", server_folder="Some Manga", suwayomi_source_id="8598")
    unknown = Manga(category=Category.manga, title_en="Other", server_folder="Other", suwayomi_source_id="999")
    db.add(manga)
    db.add(unknown)
    db.commit()

    def _override():
        yield db

    previous = app.dependency_overrides.get(get_session)
    app.dependency_overrides[get_session] = _override
    try:
        with TestClient(app) as client:
            text_ = client.get(f"/manga/{manga.id}").text
            assert "<dt>Extension</dt>" in text_ and "Ortega Scans" in text_
            assert "absente de la" in client.get(f"/manga/{unknown.id}").text
            assert '<td class="ext-count"><strong>1</strong></td>' in client.get("/suwayomi/extensions").text
    finally:
        if previous is None:
            app.dependency_overrides.pop(get_session, None)
        else:
            app.dependency_overrides[get_session] = previous


def test_suwayomi_source_column_added_to_existing_manga_table(monkeypatch, tmp_path):
    engine = sa_create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE manga (id INTEGER PRIMARY KEY, category VARCHAR, title_en VARCHAR, server_folder VARCHAR)"))
        conn.execute(text("INSERT INTO manga (category, title_en, server_folder) VALUES ('manga', 'Old', 'Old')"))
    monkeypatch.setattr(database, "engine", engine)

    database.init_db()

    assert "suwayomi_source_id" in {c["name"] for c in inspect(engine).get_columns("manga")}
    with engine.connect() as conn:
        assert conn.execute(text("SELECT title_en, suwayomi_source_id FROM manga")).one() == ("Old", None)


def test_detail_page_shows_suwayomi_manga_id(db, monkeypatch):
    from app.config import settings
    from app.models import Category, Manga

    monkeypatch.setattr(settings, "suwayomi_url", "http://suwayomi.local/")
    linked = Manga(category=Category.manga, title_en="Linked", server_folder="Linked", suwayomi_manga_id=4242)
    unlinked = Manga(category=Category.manga, title_en="Unlinked", server_folder="Unlinked")
    db.add(linked)
    db.add(unlinked)
    db.commit()

    def _override():
        yield db

    previous = app.dependency_overrides.get(get_session)
    app.dependency_overrides[get_session] = _override
    try:
        with TestClient(app) as client:
            text_ = client.get(f"/manga/{linked.id}").text
            assert "<dt>ID Suwayomi</dt>" in text_ and "<code>4242</code>" in text_
            assert 'href="http://suwayomi.local/manga/4242"' in text_
            assert "pas encore lié à Suwayomi" in client.get(f"/manga/{unlinked.id}").text
    finally:
        if previous is None:
            app.dependency_overrides.pop(get_session, None)
        else:
            app.dependency_overrides[get_session] = previous
