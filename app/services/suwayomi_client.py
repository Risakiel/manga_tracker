"""Client for the Suwayomi Server GraphQL API (`{SUWAYOMI_URL}/api/graphql`).

Field names below were confirmed against the Suwayomi-Server source
(MangaType.kt / MangaQuery.kt) at implementation time, not against a live
instance -- if the deployed server version differs, adjust this query first
(GraphQL introspection against the real instance is the fastest way to check).
"""

from dataclasses import dataclass, field
from typing import Optional

import httpx

from app.config import settings

_LIBRARY_QUERY = """
query LibraryMangas($after: Cursor) {
  mangas(condition: { inLibrary: true }, first: 500, after: $after) {
    totalCount
    pageInfo { hasNextPage endCursor }
    nodes {
      id
      title
      author
      artist
      status
      genre
      thumbnailUrl
      sourceId
      downloadCount
      chapters { totalCount }
      categories { nodes { name } }
    }
  }
}
"""

_CATEGORIES_QUERY = """
query Categories {
  categories {
    nodes { id name order }
  }
}
"""

# Suwayomi genre tags (copied from the source site) that reliably signal adult
# content -- used to auto-classify newly-imported manga as Manga vs Pornhwa.
# Confirmed against this user's real library: "pornhwa"/"pornwha" (137
# occurrences), "hentai", "adulte"/"adult", "hardcore", "smut" all show up
# exclusively on titles already tracked as Pornhwa.
_ADULT_GENRE_KEYWORDS = {"pornhwa", "pornwha", "hentai", "adulte", "adult", "hardcore", "smut"}


@dataclass
class SuwayomiManga:
    id: int
    title: str
    author: Optional[str] = None
    artist: Optional[str] = None
    status: str = ""
    genres: list[str] = field(default_factory=list)
    thumbnail_url: Optional[str] = None
    download_count: int = 0
    chapter_total_count: int = 0
    categories: list[str] = field(default_factory=list)
    source_id: Optional[str] = None

    @property
    def looks_adult(self) -> bool:
        return any(g.strip().lower() in _ADULT_GENRE_KEYWORDS for g in self.genres)


@dataclass
class SuwayomiUnavailable(Exception):
    reason: str

    def __str__(self) -> str:
        return self.reason


def _client() -> httpx.Client:
    auth = None
    if settings.suwayomi_username:
        auth = (settings.suwayomi_username, settings.suwayomi_password)
    return httpx.Client(timeout=30.0, auth=auth)


def fetch_library(client: Optional[httpx.Client] = None) -> list[SuwayomiManga]:
    if not settings.suwayomi_url:
        raise SuwayomiUnavailable("SUWAYOMI_URL is not configured")

    endpoint = settings.suwayomi_url.rstrip("/") + "/api/graphql"
    owns_client = client is None
    client = client or _client()
    mangas: list[SuwayomiManga] = []
    after: Optional[str] = None
    try:
        while True:
            resp = client.post(endpoint, json={"query": _LIBRARY_QUERY, "variables": {"after": after}})
            resp.raise_for_status()
            payload = resp.json()
            if payload.get("errors"):
                raise SuwayomiUnavailable(str(payload["errors"]))
            connection = payload["data"]["mangas"]
            for node in connection["nodes"]:
                # thumbnailUrl comes back as a server-relative path (e.g.
                # "/api/v1/manga/20/thumbnail"), not a full URL.
                thumbnail_url = node.get("thumbnailUrl")
                if thumbnail_url and thumbnail_url.startswith("/"):
                    thumbnail_url = settings.suwayomi_url.rstrip("/") + thumbnail_url
                mangas.append(
                    SuwayomiManga(
                        id=node["id"],
                        title=node["title"],
                        author=node.get("author"),
                        artist=node.get("artist"),
                        status=node.get("status", ""),
                        genres=node.get("genre") or [],
                        thumbnail_url=thumbnail_url,
                        download_count=node.get("downloadCount") or 0,
                        chapter_total_count=(node.get("chapters") or {}).get("totalCount", 0),
                        categories=[c["name"] for c in (node.get("categories") or {}).get("nodes", [])],
                        source_id=str(node["sourceId"]) if node.get("sourceId") is not None else None,
                    )
                )
            page_info = connection["pageInfo"]
            if not page_info.get("hasNextPage"):
                break
            after = page_info.get("endCursor")
        return mangas
    except httpx.HTTPError as exc:
        raise SuwayomiUnavailable(f"could not reach Suwayomi at {endpoint}: {exc}") from exc
    finally:
        if owns_client:
            client.close()


def fetch_categories(client: Optional[httpx.Client] = None) -> list[str]:
    """User-created Suwayomi categories, in the order set in Suwayomi.

    Suwayomi's built-in "Default" category (id 0, holds uncategorized manga)
    isn't a user category, so it's left out."""
    if not settings.suwayomi_url:
        raise SuwayomiUnavailable("SUWAYOMI_URL is not configured")

    endpoint = settings.suwayomi_url.rstrip("/") + "/api/graphql"
    owns_client = client is None
    client = client or _client()
    try:
        resp = client.post(endpoint, json={"query": _CATEGORIES_QUERY})
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("errors"):
            raise SuwayomiUnavailable(str(payload["errors"]))
        nodes = [n for n in payload["data"]["categories"]["nodes"] if n.get("id") != 0]
        nodes.sort(key=lambda n: (n.get("order") or 0, n.get("id") or 0))
        return [n["name"] for n in nodes]
    except httpx.HTTPError as exc:
        raise SuwayomiUnavailable(f"could not reach Suwayomi at {endpoint}: {exc}") from exc
    finally:
        if owns_client:
            client.close()


_EXTENSIONS_QUERY = """
query InstalledExtensions {
  extensions(condition: { isInstalled: true }) {
    nodes {
      pkgName
      name
      lang
      versionName
      versionCode
      isNsfw
      isObsolete
      hasUpdate
      iconUrl
      source { nodes { id name displayName lang isNsfw } }
    }
  }
}
"""


@dataclass
class SuwayomiSourceInfo:
    id: str
    name: str
    display_name: str = ""
    lang: str = ""
    is_nsfw: bool = False


@dataclass
class SuwayomiExtensionInfo:
    pkg_name: str
    name: str
    lang: str = ""
    version_name: str = ""
    version_code: Optional[int] = None
    is_nsfw: bool = False
    is_obsolete: bool = False
    has_update: bool = False
    icon_url: Optional[str] = None
    sources: list[SuwayomiSourceInfo] = field(default_factory=list)


def fetch_installed_extensions(client: Optional[httpx.Client] = None) -> list[SuwayomiExtensionInfo]:
    """Every extension currently installed in Suwayomi, with its source(s).
    Uses only fields present in both older (isNsfw/versionCode) and newer
    Suwayomi releases, where they are merely deprecated."""
    if not settings.suwayomi_url:
        raise SuwayomiUnavailable("SUWAYOMI_URL is not configured")

    base = settings.suwayomi_url.rstrip("/")
    endpoint = base + "/api/graphql"
    owns_client = client is None
    client = client or _client()
    try:
        resp = client.post(endpoint, json={"query": _EXTENSIONS_QUERY})
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("errors"):
            raise SuwayomiUnavailable(str(payload["errors"]))
        extensions: list[SuwayomiExtensionInfo] = []
        for node in payload["data"]["extensions"]["nodes"]:
            icon_url = node.get("iconUrl")
            if icon_url and icon_url.startswith("/"):
                icon_url = base + icon_url
            sources = [
                SuwayomiSourceInfo(
                    id=str(src["id"]),
                    name=src.get("name") or "",
                    display_name=src.get("displayName") or "",
                    lang=src.get("lang") or "",
                    is_nsfw=bool(src.get("isNsfw")),
                )
                for src in (node.get("source") or {}).get("nodes", [])
            ]
            extensions.append(
                SuwayomiExtensionInfo(
                    pkg_name=node["pkgName"],
                    name=node.get("name") or node["pkgName"],
                    lang=node.get("lang") or "",
                    version_name=node.get("versionName") or "",
                    version_code=node.get("versionCode"),
                    is_nsfw=bool(node.get("isNsfw")),
                    is_obsolete=bool(node.get("isObsolete")),
                    has_update=bool(node.get("hasUpdate")),
                    icon_url=icon_url,
                    sources=sources,
                )
            )
        return extensions
    except httpx.HTTPError as exc:
        raise SuwayomiUnavailable(f"could not reach Suwayomi at {endpoint}: {exc}") from exc
    finally:
        if owns_client:
            client.close()


_CHAPTER_NAMES_QUERY = """
query MangaChapterNames($mangaId: Int!) {
  chapters(condition: { mangaId: $mangaId }, first: 200) {
    nodes { name }
  }
}
"""


def fetch_chapter_names(manga_id: int, client: Optional[httpx.Client] = None) -> list[str]:
    """The chapter names Suwayomi lists for a manga ("Chapter 12", "Tome 3",
    ...) -- what tells a volume-based source from a chapter-based one."""
    if not settings.suwayomi_url:
        raise SuwayomiUnavailable("SUWAYOMI_URL is not configured")

    endpoint = settings.suwayomi_url.rstrip("/") + "/api/graphql"
    owns_client = client is None
    client = client or _client()
    try:
        resp = client.post(endpoint, json={"query": _CHAPTER_NAMES_QUERY, "variables": {"mangaId": manga_id}})
        resp.raise_for_status()
        payload = resp.json()
        if payload.get("errors"):
            raise SuwayomiUnavailable(str(payload["errors"]))
        return [node.get("name") or "" for node in payload["data"]["chapters"]["nodes"]]
    except httpx.HTTPError as exc:
        raise SuwayomiUnavailable(f"could not reach Suwayomi at {endpoint}: {exc}") from exc
    finally:
        if owns_client:
            client.close()


def manga_web_url(manga_id: int) -> str | None:
    """Link to this manga's page in the Suwayomi web UI, or None when no
    Suwayomi URL is configured."""
    if not settings.suwayomi_url:
        return None
    return f"{settings.suwayomi_url.rstrip('/')}/manga/{manga_id}"
