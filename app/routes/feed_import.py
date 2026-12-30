"""Import d'un flux RSS/Atom : chaque entrée devient un lien.

Contrairement à FreshRSS, rien n'est renvoyé à la source : le dossier (racine) est retrouvé
par son nom, et un renommage en fait seulement créer un nouveau. Les URL déjà
vues sont mémorisées : un lien supprimé ou purgé ne revient pas.
"""
import asyncio
import logging
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Optional

from bs4 import BeautifulSoup
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from lxml import etree
from sqlalchemy import func
from sqlmodel import Session, select

from ..auth import get_current_user
from ..background import spawn
from ..crypto import decrypt, encrypt
from ..database import engine, get_session, release_connection
from ..models import FeedImportConfig, Folder, Link, User
from ..ratelimit import rate_limit
from ..templates_cfg import templates
from ..utils import sidebar_data
from .links import _assert_public_url, _safe_url, _UnsafeRedirect, refresh_links_meta, safe_request
from .links.constants import MAX_DESC_LEN, MAX_TITLE_LEN, MAX_URL_LEN
from .links.enrichment import _parse_sem

logger = logging.getLogger("excerpta.feed_import")

settings_router = APIRouter()

_ATOM = "{http://www.w3.org/2005/Atom}"
# Agent explicite : certains sites refusent les agents génériques.
_HEADERS = {"User-Agent": "Excerpta/1.0 (feed import)"}
_MAX_ENTRIES = 1000
_MAX_SEEN = 5000
_MAX_SEEN_CHARS = 1024 * 1024
# HTML de description gardé par entrée, et analysé pour tout le flux.
_MAX_ENTRY_HTML = 32 * 1024
_MAX_FEED_HTML = 4 * 1024 * 1024
_SYNC_DEADLINE = 120
_MAX_FEEDS = 50  # par compte
_RSS1 = "{http://purl.org/rss/1.0/}"
_DC = "{http://purl.org/dc/elements/1.1/}"


def _naive_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _parse_date(raw: Optional[str]) -> Optional[datetime]:
    raw = (raw or "")[:100].strip()
    if not raw:
        return None
    try:
        return _naive_utc(datetime.fromisoformat(raw.replace("Z", "+00:00")))
    except ValueError:
        pass
    try:
        return _naive_utc(parsedate_to_datetime(raw))
    except (TypeError, ValueError):
        return None


def _text(el, limit: int = MAX_URL_LEN + 1) -> str:
    """Texte d'un élément, enfants compris (contenu Atom de type xhtml), coupé à `limit`."""
    if el is None:
        return ""
    parts, size = [], 0
    for part in el.itertext():
        if not parts:
            part = part.lstrip()
        if not part:
            continue
        parts.append(part[:limit - size])
        size += len(parts[-1])
        if size >= limit:
            break
    return "".join(parts).strip()


def _outermost(root, tag: str):
    """Les éléments `tag`, sans ceux imbriqués dans un autre : chaque niveau
    recopiait le texte de tous les suivants."""
    return (el for el in root.iter(tag) if next(el.iterancestors(tag), None) is None)


def _html_text(raw: str) -> str:
    if not raw:
        return ""
    try:
        return BeautifulSoup(raw, "html.parser").get_text(" ", strip=True)[:MAX_DESC_LEN]
    except ValueError:  # « &#999…; » trop long
        return ""


def parse_feed(body: bytes, known: frozenset = frozenset()) -> list[dict]:
    """Entrées d'un flux Atom ou RSS 2.0 : url, title, description, published.

    `known` : URL déjà importées, dont la description n'est pas extraite. C'est
    l'étape coûteuse, et presque tout le flux est déjà connu à chaque passage.
    """
    # Ni entités externes ni réseau : le flux vient d'une URL saisie par l'utilisateur.
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    try:
        root = etree.fromstring(body, parser)
    except etree.XMLSyntaxError as exc:
        raise RuntimeError(f"Invalid feed ({exc})")
    entries: list[dict] = []

    def _add(url: str, title, descriptions, published) -> bool:
        """Retient l'entrée si son adresse est valide ; faux quand le plafond est atteint."""
        if url and len(url) <= MAX_URL_LEN and _safe_url(url):
            entries.append({
                "url": url,
                "title": _text(title, MAX_TITLE_LEN),
                "description": "" if url in known else next(
                    (t for t in (_text(d, _MAX_ENTRY_HTML) for d in descriptions) if t), ""),
                "published": _parse_date(published),
            })
        return len(entries) < _MAX_ENTRIES

    for entry in _outermost(root, f"{_ATOM}entry"):
        url = ""
        for link in entry.findall(f"{_ATOM}link"):
            if link.get("rel", "alternate") == "alternate" and link.get("href", "").startswith("http"):
                url = link.get("href")
                break
        if not _add(url, entry.find(f"{_ATOM}title"),
                    (entry.find(f"{_ATOM}content"), entry.find(f"{_ATOM}summary")),
                    entry.findtext(f"{_ATOM}published") or entry.findtext(f"{_ATOM}updated")):
            break
    # RSS 2.0 (sans espace de noms) et RSS 1.0 / RDF
    for ns in ("", _RSS1):
        for item in _outermost(root, f"{ns}item"):
            if len(entries) >= _MAX_ENTRIES or not _add(
                    _text(item.find(f"{ns}link")), item.find(f"{ns}title"), (item.find(f"{ns}description"),),
                    item.findtext("pubDate") or item.findtext(f"{_DC}date")):
                break
    budget = _MAX_FEED_HTML
    for e in entries:
        budget -= len(e["description"])
        e["description"] = _html_text(e["description"]) if budget > 0 and e["description"] else ""
    return entries


async def _fetch_feed(url: str, known: frozenset = frozenset()) -> list[dict]:
    # Les messages de la garde SSRF citent l'URL, donc le jeton du flux : remplacés.
    try:
        resp = await safe_request("GET", url, headers=_HEADERS)
    except _UnsafeRedirect:
        raise RuntimeError("Feed URL refused (private address or unsafe redirect)")
    if resp.status_code != 200:
        raise RuntimeError(f"Feed returned HTTP {resp.status_code}")
    # Hors de la boucle d'événements : un gros flux la bloquait plusieurs secondes.
    async with _parse_sem:
        return await asyncio.to_thread(parse_feed, resp.content, known)


MIN_INTERVAL, MAX_INTERVAL = 5, 1440  # minutes ; plancher pour ne pas marteler les sites


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# Par compte : deux flux d'un même compte peuvent porter la même URL.
_sync_locks: dict[int, asyncio.Lock] = {}


class FeedChanged(RuntimeError):
    """Flux supprimé ou modifié pendant sa synchro : ne rien écrire dessus."""


def _bounded_seen(urls: list[str]) -> str:
    kept, size = [], 0
    for url in list(dict.fromkeys(urls))[:_MAX_SEEN]:
        size += len(url) + 1
        if size > _MAX_SEEN_CHARS:
            break
        kept.append(url)
    return "\n".join(kept)


async def sync_feed(config: FeedImportConfig, session: Session) -> int:
    """Importe les nouvelles entrées du flux. Retourne le nombre de liens ajoutés."""
    lock = _sync_locks.setdefault(config.user_id, asyncio.Lock())
    # Aucune connexion gardée pendant l'attente du verrou ni du réseau (voir freshrss.sync_user).
    release_connection(session)
    async with lock:
        session.refresh(config)
        feed_id, owner, source = config.id, config.user_id, config.feed_url
        seen = config.seen_urls.split("\n") if config.seen_urls else []
        release_connection(session)
        # Un serveur lent ne doit pas arrêter l'import des autres flux.
        async with asyncio.timeout(_SYNC_DEADLINE):
            entries = await _fetch_feed(decrypt(source), frozenset(seen))

        config = session.get(FeedImportConfig, feed_id, populate_existing=True)
        if not config or (config.user_id, config.feed_url) != (owner, source):
            raise FeedChanged("Feed settings changed during the sync")

        folder = session.exec(
            select(Folder).where(Folder.user_id == config.user_id, Folder.name == config.group_name,
                                 Folder.parent_id == None)  # noqa: E711
        ).first()
        if not folder:
            folder = Folder(user_id=config.user_id, name=config.group_name)
            session.add(folder)
            session.flush()

        urls = [e["url"] for e in entries]
        existing = set(seen)
        existing |= set(session.exec(
            select(Link.url).where(Link.user_id == config.user_id, Link.url.in_(urls))
        ).all()) if urls else set()

        new_links: list[Link] = []
        for e in entries:
            if e["url"] in existing:
                continue
            created = e["published"]
            link = Link(
                user_id=config.user_id,
                url=e["url"],
                title=(e["title"] or e["url"])[:MAX_TITLE_LEN],
                description=e["description"],
                folder_id=folder.id,
                **({"created_at": created, "updated_at": created} if created else {}),
            )
            session.add(link)
            new_links.append(link)
            existing.add(e["url"])
        if new_links:
            session.flush()

        # Le plus récent d'abord, borné : le flux ne rend que ses dernières entrées.
        config.seen_urls = _bounded_seen(urls + seen)
        config.last_sync = _now()
        config.last_error = ""
        config.synced_count += len(new_links)
        session.add(config)
        to_refresh = [(link.id, link.url) for link in new_links]
        session.commit()

        if to_refresh:
            spawn(refresh_links_meta(to_refresh), name="feed-import-refresh")
        return len(to_refresh)


def _sync_error(exc: Exception) -> str:
    """Message sans l'URL du flux (elle porte un jeton) : les nôtres, ou le type d'erreur."""
    if isinstance(exc, RuntimeError):
        return str(exc)
    return f"Feed unreachable or invalid response ({type(exc).__name__})"


async def _sync_recording_error(config: FeedImportConfig, session: Session) -> int:
    """sync_feed, en notant l'échec sur le flux (affiché dans les réglages).

    L'heure de la tentative est notée aussi : un flux en erreur attend son
    intervalle au lieu d'être retenté chaque minute.
    """
    try:
        return await sync_feed(config, session)
    except FeedChanged:
        session.rollback()
        raise
    except Exception as exc:
        session.rollback()
        config.last_error, config.last_sync = _sync_error(exc)[:500], _now()
        session.add(config)
        session.commit()
        raise


def _is_due(config: FeedImportConfig, now: datetime) -> bool:
    return config.last_sync is None or config.last_sync + timedelta(minutes=config.interval_minutes) <= now


async def sync_due_feeds() -> None:
    """Synchronise les flux actifs dont l'intervalle est écoulé (comptes actifs seulement)."""
    now = _now()
    with Session(engine) as session:
        # Sans `seen_urls`, volumineux : cette lecture a lieu chaque minute.
        due = [c.id for c in session.exec(
            select(FeedImportConfig.id, FeedImportConfig.last_sync, FeedImportConfig.interval_minutes)
            .join(User, User.id == FeedImportConfig.user_id)
            .where(FeedImportConfig.is_enabled == True, FeedImportConfig.feed_url != "",  # noqa: E712
                   User.is_active == True)  # noqa: E712
        ).all() if _is_due(c, now)]
    for cid in due:
        try:
            with Session(engine) as session:
                cfg = session.get(FeedImportConfig, cid)
                owner = session.get(User, cfg.user_id) if cfg else None
                # Revérifié ici : désactivé, peut-être, depuis le relevé de la liste.
                if owner and owner.is_active and cfg.is_enabled:
                    user_id = owner.id
                    added = await _sync_recording_error(cfg, session)
                    logger.info("Feed import #%d user_id=%d : +%d links", cid, user_id, added)
        except Exception as exc:
            logger.error("Feed import error #%d : %s", cid, _sync_error(exc))


# ── Page de configuration ─────────────────────────────────────────────────────

def _owned(session: Session, user_id: int, feed_id: int) -> FeedImportConfig:
    config = session.get(FeedImportConfig, feed_id)
    if not config or config.user_id != user_id:
        raise HTTPException(status_code=404)
    return config


def _interval(raw: int) -> int:
    return min(max(raw, MIN_INTERVAL), MAX_INTERVAL)


async def _checked_url(raw: str) -> str:
    url = raw.strip()[:2000]
    if url and not await _assert_public_url(url):
        raise HTTPException(status_code=400, detail="Invalid feed URL or private address")
    return url


@settings_router.get("/settings/feed-import", response_class=HTMLResponse)
async def feed_import_form(
    request: Request,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session, scope="function"),
):
    feeds = session.exec(
        select(FeedImportConfig).where(FeedImportConfig.user_id == current_user.id).order_by(FeedImportConfig.id)
    ).all()
    return templates.TemplateResponse(
        request,
        "settings/feed_import.html",
        {"user": current_user, "feeds": feeds, "min_interval": MIN_INTERVAL, "max_interval": MAX_INTERVAL,
         **sidebar_data(session, current_user.id)},
    )


@settings_router.post("/settings/feed-import", dependencies=[Depends(rate_limit(20, 3600))])
async def feed_import_add(
    feed_url: str = Form(...),
    group_name: str = Form("Feeds"),
    interval_minutes: int = Form(30),
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session, scope="function"),
):
    user_id = current_user.id
    if session.exec(select(func.count()).select_from(FeedImportConfig)
                    .where(FeedImportConfig.user_id == user_id)).one() >= _MAX_FEEDS:
        raise HTTPException(status_code=400, detail=f"Limit of {_MAX_FEEDS} feeds reached")
    release_connection(session)  # la résolution DNS peut durer
    url = await _checked_url(feed_url)
    if not url:
        raise HTTPException(status_code=400, detail="Missing feed URL")
    session.add(FeedImportConfig(
        user_id=user_id, feed_url=encrypt(url), group_name=group_name.strip()[:200] or "Feeds",
        interval_minutes=_interval(interval_minutes), is_enabled=True,
    ))
    session.commit()
    return RedirectResponse(url="/settings/feed-import?saved=1", status_code=303)


@settings_router.post("/settings/feed-import/{feed_id}", dependencies=[Depends(rate_limit(60, 3600))])
async def feed_import_save(
    feed_id: int,
    feed_url: str = Form(""),
    group_name: str = Form("Feeds"),
    interval_minutes: int = Form(30),
    is_enabled: Optional[str] = Form(default=None),
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session, scope="function"),
):
    user_id = current_user.id
    _owned(session, user_id, feed_id)
    release_connection(session)
    url = await _checked_url(feed_url)
    config = _owned(session, user_id, feed_id)
    if url:  # vide = garder l'URL actuelle (elle n'est jamais réaffichée)
        if decrypt(config.feed_url) != url:
            # Nouveau flux : compteurs, erreur et URL vues repartent de zéro.
            config.last_sync, config.synced_count, config.seen_urls, config.last_error = None, 0, "", ""
        config.feed_url = encrypt(url)
    config.group_name = group_name.strip()[:200] or "Feeds"
    config.interval_minutes = _interval(interval_minutes)
    config.is_enabled = is_enabled is not None
    session.add(config)
    session.commit()
    return RedirectResponse(url="/settings/feed-import?saved=1", status_code=303)


@settings_router.post("/settings/feed-import/{feed_id}/delete")
async def feed_import_delete(
    feed_id: int,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session, scope="function"),
):
    # Les liens déjà importés restent, avec leur dossier.
    session.delete(_owned(session, current_user.id, feed_id))
    session.commit()
    return RedirectResponse(url="/settings/feed-import?deleted=1", status_code=303)


@settings_router.post("/settings/feed-import/{feed_id}/sync-now", dependencies=[Depends(rate_limit(10, 3600))])
async def feed_import_sync_now(
    feed_id: int,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session, scope="function"),
):
    config = _owned(session, current_user.id, feed_id)
    try:
        added = await _sync_recording_error(config, session)
    except Exception as exc:
        # L'erreur est affichée sur la carte du flux plutôt qu'en page d'erreur brute.
        logger.warning("Feed import failed #%d : %s", feed_id, _sync_error(exc))
        return RedirectResponse(url="/settings/feed-import?failed=1", status_code=303)
    return RedirectResponse(url=f"/settings/feed-import?synced={added}", status_code=303)
