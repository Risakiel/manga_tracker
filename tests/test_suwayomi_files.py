import os

os.environ["ENABLE_SCHEDULER"] = "false"

import zipfile
from pathlib import Path

import pytest
from sqlalchemy.pool import StaticPool
from sqlmodel import Session, SQLModel, create_engine, select

from app.config import settings
from app.models import Category, Manga, SuwayomiSource, SyncLog, SyncSource
from app.services import suwayomi_files
from app.services.suwayomi_files import normalized_name


@pytest.fixture()
def session():
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


@pytest.fixture()
def library(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "library_root", tmp_path)
    monkeypatch.setattr(settings, "suwayomi_downloads_dir", "")
    monkeypatch.setattr(settings, "suwayomi_conflicts_dir", "")
    monkeypatch.setattr(settings, "suwayomi_filing_min_age_seconds", 0)
    for name in ("Manga", "Pornhwa", "Suwayomi/mangas"):
        (tmp_path / name).mkdir(parents=True)
    return tmp_path


def make_cbz(path: Path, pages: int, padding: int = 0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        for i in range(pages):
            archive.writestr(f"{i:03d}.jpg", b"x" * (10 + padding))
    return path


def add_manga(session, title, category=Category.manga, **kwargs) -> Manga:
    manga = Manga(category=category, title_en=title, server_folder=kwargs.pop("server_folder", title), **kwargs)
    session.add(manga)
    session.commit()
    session.refresh(manga)
    return manga


@pytest.mark.parametrize(
    "name,expected",
    [
        ("Chapitre 5 Ch.5.cbz", "Ch_0005.cbz"),
        ("Chapitre 42.5 Ch.42.5.cbz", "Ch_0042.5.cbz"),
        ("chapter 123.cbz", "Ch_0123.cbz"),
        ("Ch 7.cbz", "Ch_0007.cbz"),
        ("Volume 3.cbz", "Vol_0003.cbz"),
        ("Vol.12 Le retour.cbz", "Vol_0012.cbz"),
        ("Oneshot.cbz", "Oneshot.cbz"),
    ],
)
def test_normalized_name(name, expected):
    assert normalized_name(name) == expected


def test_files_validated_manga_into_its_category(session, library):
    manga = add_manga(session, "La Tutrice", Category.pornhwa)
    make_cbz(library / "Suwayomi/mangas/Hentai Origines (FR)/La Tutrice/Chapitre 1.cbz", 3)
    make_cbz(library / "Suwayomi/mangas/Hentai Origines (FR)/La Tutrice/Chapitre 2.cbz", 3)

    result = suwayomi_files.file_all(session)

    assert result["moved"] == 2
    assert (library / "Pornhwa/La Tutrice/Ch_0001.cbz").is_file()
    assert (library / "Pornhwa/La Tutrice/Ch_0002.cbz").is_file()
    # Emptied Suwayomi folders are cleaned up, the root stays.
    assert not (library / "Suwayomi/mangas/Hentai Origines (FR)").exists()
    assert (library / "Suwayomi/mangas").is_dir()
    log = session.exec(select(SyncLog).where(SyncLog.source == SyncSource.files)).one()
    assert log.manga_id == manga.id
    assert "2 déplacé(s)" in log.message


def test_pending_and_unknown_mangas_are_left_in_place(session, library):
    add_manga(session, "Not Yet", suwayomi_review_pending=True)
    pending = make_cbz(library / "Suwayomi/mangas/Src (FR)/Not Yet/Chapitre 1.cbz", 3)
    unknown = make_cbz(library / "Suwayomi/mangas/Src (FR)/Who Knows/Chapitre 1.cbz", 3)

    result = suwayomi_files.file_all(session)

    assert result == {"moved": 0, "conflicts": 0, "waiting": 1, "unknown": 1}
    assert pending.is_file() and unknown.is_file()


def test_recent_or_incomplete_cbz_is_skipped(session, library, monkeypatch):
    add_manga(session, "Busy")
    folder = library / "Suwayomi/mangas/Src (FR)/Busy"
    folder.mkdir(parents=True)
    partial = folder / "Chapitre 1.cbz"
    partial.write_bytes(b"PK\x03\x04 not finished")

    suwayomi_files.file_all(session)
    assert partial.is_file()

    monkeypatch.setattr(settings, "suwayomi_filing_min_age_seconds", 3600)
    recent = make_cbz(folder / "Chapitre 2.cbz", 3)
    suwayomi_files.file_all(session)
    assert recent.is_file()


def test_existing_file_rules(session, library):
    add_manga(session, "Solo")
    src = library / "Suwayomi/mangas/Src (FR)/Solo"
    dest = library / "Manga/Solo"
    # 1: identical -> Suwayomi copy removed
    make_cbz(dest / "Ch_0001.cbz", 3)
    make_cbz(src / "Chapitre 1.cbz", 3)
    # 2: more pages -> replaced
    make_cbz(dest / "Ch_0002.cbz", 3)
    make_cbz(src / "Chapitre 2.cbz", 5)
    # 3: fewer pages -> conflict, library copy kept
    make_cbz(dest / "Ch_0003.cbz", 5)
    make_cbz(src / "Chapitre 3.cbz", 3)
    # 4: same pages, bigger -> replaced
    make_cbz(dest / "Ch_0004.cbz", 3)
    make_cbz(src / "Chapitre 4.cbz", 3, padding=500)

    result = suwayomi_files.file_all(session)

    assert result["moved"] == 2
    assert result["conflicts"] == 1
    assert suwayomi_files.count_pages(dest / "Ch_0002.cbz") == 5
    assert suwayomi_files.count_pages(dest / "Ch_0003.cbz") == 5
    conflicts = list((library / "_Suwayomi_Conflicts/Manga/Solo").iterdir())
    assert len(conflicts) == 1 and conflicts[0].name.endswith("__Ch_0003.cbz")
    assert (dest / "Ch_0004.cbz").stat().st_size > 200
    assert not src.exists()
    log = session.exec(select(SyncLog).where(SyncLog.source == SyncSource.files)).one()
    assert log.status.value == "error"  # a conflict is flagged in the history


def test_dry_run_touches_nothing(session, library):
    add_manga(session, "Dry")
    cbz = make_cbz(library / "Suwayomi/mangas/Src (FR)/Dry/Chapitre 1.cbz", 3)

    result = suwayomi_files.file_all(session, dry_run=True)

    assert result["moved"] == 1
    assert cbz.is_file()
    assert not (library / "Manga/Dry").exists()
    messages = [log.message for log in session.exec(select(SyncLog)).all()]
    assert any(m.startswith("[simulation] Rangement vers Manga/Dry") for m in messages)


def test_uses_existing_server_folder_and_suwayomi_title(session, library):
    (library / "Manga/Father I Dont Want This Marriage").mkdir()
    add_manga(
        session,
        "Father, I Don't Want this Marriage! (renamed)",
        suwayomi_title="Father, I Don't Want this Marriage!",
        server_folder="Father I Dont Want This Marriage",
    )
    make_cbz(library / "Suwayomi/mangas/Manga-Scantrad (FR)/Father, I Don't Want this Marriage!/Chapitre 52.cbz", 3)

    suwayomi_files.file_all(session)

    assert (library / "Manga/Father I Dont Want This Marriage/Ch_0052.cbz").is_file()


def test_same_title_on_two_sources_is_disambiguated_by_source(session, library):
    session.add(SuwayomiSource(source_id="1", extension_pkg_name="a", name="Source A", lang="fr"))
    session.add(SuwayomiSource(source_id="2", extension_pkg_name="b", name="Source B", lang="en"))
    session.commit()
    add_manga(session, "Twin", Category.manga, suwayomi_source_id="1")
    add_manga(session, "Twin", Category.pornhwa, suwayomi_source_id="2", server_folder="Twin")
    make_cbz(library / "Suwayomi/mangas/Source B (EN)/Twin/Chapitre 1.cbz", 3)

    suwayomi_files.file_all(session)

    assert (library / "Pornhwa/Twin/Ch_0001.cbz").is_file()


def test_file_manga_only_touches_that_manga(session, library):
    target = add_manga(session, "Mine", Category.pornhwa)
    add_manga(session, "Other")
    make_cbz(library / "Suwayomi/mangas/Src (FR)/Mine/Chapitre 1.cbz", 3)
    other = make_cbz(library / "Suwayomi/mangas/Src (FR)/Other/Chapitre 1.cbz", 3)

    suwayomi_files.file_manga(session, target)

    assert (library / "Pornhwa/Mine/Ch_0001.cbz").is_file()
    assert other.is_file()


def test_read_only_share_is_reported(session, library, monkeypatch):
    add_manga(session, "Ro")
    cbz = make_cbz(library / "Suwayomi/mangas/Src (FR)/Ro/Chapitre 1.cbz", 3)
    monkeypatch.setattr(suwayomi_files.os, "access", lambda path, mode: False)

    result = suwayomi_files.file_all(session)

    assert "lecture seule" in result["error"]
    assert cbz.is_file()
