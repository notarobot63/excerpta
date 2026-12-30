import asyncio
import io
import json
import logging
import time
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlsplit

import qrcode
from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse, Response, StreamingResponse
from sqlalchemy import func, or_, text, update
from sqlmodel import Session, select

from ..auth import get_current_user
from ..background import spawn
from ..config import settings as cfg
from ..crypto import decrypt
from ..database import engine as db_engine, get_session
from ..demo import forbid_in_demo_dep
from ..models import Folder, FreshRSSConfig, Link, LinkTagLink, Tag, User
from ..netscape import build_bookmarks, parse_bookmarks
from ..ratelimit import rate_limit
from ..templates_cfg import templates
from ..limits import MAX_FOLDERS
from ..utils import get_or_create_tags, retire_slug, slug_taken, without_reader, refresh_link_fts, set_new_api_key, sidebar_data, slugify
from .freshrss import forget_freshrss_folder, freshrss_folder
from .links import (_archive_many, _assert_public_url, _fetch_and_update_meta,
                     _safe_stream, _safe_url, _UnsafeRedirect, hostname_exists,
                    refresh_links_meta)

router = APIRouter()

logger = logging.getLogger("excerpta.settings")


# ── Helpers ──────────────────────────────────────────────────────────────────

def _import_folder(session: Session, user_id: int, path: tuple, cache: dict, room: list[int]) -> Optional[int]:
    """Identifiant du dossier désigné par `path` (noms de la racine au plus
    profond), créé au besoin. Un dossier existant de même nom sous le même
    parent est réutilisé : réimporter un fichier ne duplique pas l'arbre.
    `room[0]` : dossiers que le compte peut encore créer ; ensuite, le lien va
    dans le dernier dossier existant du chemin."""
    parent_id = None
    for depth in range(1, len(path) + 1):
        key = path[:depth]
        if key in cache:
            parent_id = cache[key]
            continue
        name = path[depth - 1]
        folder = session.exec(
            select(Folder).where(
                Folder.user_id == user_id, Folder.name == name, Folder.parent_id == parent_id,
            )
        ).first()
        if not folder:
            if room[0] <= 0:
                return parent_id
            room[0] -= 1
            siblings = session.exec(
                select(Folder.sort_order).where(Folder.user_id == user_id, Folder.parent_id == parent_id)
            ).all()
            folder = Folder(user_id=user_id, name=name, parent_id=parent_id,
                            sort_order=max(siblings, default=-1) + 1)
            session.add(folder)
            session.flush()
        cache[key] = parent_id = folder.id
    return parent_id


# Liens importés par transaction. SQLite n'admet qu'un écrivain : une transaction
# unique faisait attendre toutes les autres écritures pendant l'import entier.
_IMPORT_BATCH = 50


def _import_bookmarks(bind, user_id: int, html: str) -> tuple[list[tuple[int, str]], int]:
    """Importe un fichier Netscape. Retourne les liens créés `(id, url)` et le
    nombre d'entrées ignorées.

    Exécuté dans un thread, avec sa propre session : sur la boucle d'événements,
    un import de quelques milliers de favoris gelait toute l'application. Chaque
    lot est validé séparément ; un import interrompu se reprend en renvoyant le
    fichier, les liens déjà présents étant ignorés.
    """
    items = parse_bookmarks(html)
    new_links: list[tuple[int, str]] = []
    with Session(bind, expire_on_commit=False) as session:
        for start in range(0, len(items), _IMPORT_BATCH):
            batch = items[start:start + _IMPORT_BATCH]
            # Verrou d'écriture pris avant de lire les URL existantes : un ajout
            # simultané ne peut plus se glisser entre le contrôle et l'insertion.
            session.execute(text("BEGIN IMMEDIATE"))
            owner = session.get(User, user_id)
            if not owner or not owner.is_active:  # compte supprimé ou désactivé entre deux lots
                break
            # Relus à chaque lot : un dossier a pu être supprimé depuis le précédent.
            folder_cache: dict = {}
            room = [MAX_FOLDERS - session.exec(
                select(func.count()).select_from(Folder).where(Folder.user_id == user_id)).one()]
            existing_urls = set(session.exec(
                select(Link.url).where(Link.user_id == user_id, Link.url.in_([i["url"] for i in batch]))
            ).all())
            created: list[tuple[Link, list]] = []
            for item in batch:
                if item["url"] in existing_urls or not _safe_url(item["url"]):
                    continue
                existing_urls.add(item["url"])
                link = Link(
                    user_id=user_id,
                    url=item["url"],
                    title=item["title"],
                    note=item["note"],
                    description="",
                    favicon_url=item["favicon_url"],
                    folder_id=_import_folder(session, user_id, item["folder_path"], folder_cache, room),
                    **({"created_at": item["created_at"], "updated_at": item["created_at"]}
                       if item["created_at"] else {}),
                )
                session.add(link)
                created.append((link, item["tags"]))
            session.flush()
            tagged = []
            for link, names in created:
                tags = get_or_create_tags(session, user_id, names)
                session.add_all([LinkTagLink(link_id=link.id, tag_id=t.id) for t in tags])
                if tags:  # sans étiquette, le déclencheur `links_ai` a déjà tout indexé
                    tagged.append((link, tags))
            session.flush()
            for link, tags in tagged:
                refresh_link_fts(session, link, tags)
            session.commit()
            new_links += [(link.id, link.url) for link, _ in created]
            session.expunge_all()
            time.sleep(0.02)  # laisse passer une écriture en attente
    return new_links, len(items) - len(new_links)


# ── Settings ──────────────────────────────────────────────────────────────────

@router.get("/settings", response_class=HTMLResponse)
async def settings_page(
    request: Request,
    archiving: int = 0,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session, scope="function"),
):
    bookmarklet = (
        "javascript:(function(){"
        f"window.open('{cfg.base_url}/links/add?url='+encodeURIComponent(window.location.href)"
        "+'&title='+encodeURIComponent(document.title),'_blank')"
        "})();"
    )
    link_count = session.execute(
        text("SELECT COUNT(*) FROM links WHERE user_id = :uid"), {"uid": user.id}
    ).scalar()
    return templates.TemplateResponse(
        request,
        "settings/index.html",
        {
            "user": user,
            "api_key_plain": decrypt(user.api_key),
            "bookmarklet": bookmarklet,
            "link_count": link_count,
            "archiving": archiving,
            **sidebar_data(session, user.id),
        },
        # La clé API figure en clair dans cette page : elle ne doit rester ni
        # dans le cache du navigateur ni dans celui d'un proxy intermédiaire.
        headers={"Cache-Control": "no-store"},
    )


# ── Page publique ────────────────────────────────────────────────────────────

@router.post("/settings/public-page", dependencies=[Depends(rate_limit(20, 3600)), Depends(forbid_in_demo_dep)])
async def save_public_page(
    public_page_title: str = Form("", max_length=100),
    public_slug: str = Form("", max_length=64),
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session, scope="function"),
):
    user.public_page_title = public_page_title.strip() or "Liens publics"

    new_slug = slugify(public_slug)
    if new_slug != (user.public_slug or ""):
        if not new_slug:
            session.add(user)
            session.commit()
            return RedirectResponse(url="/settings?slug_error=empty", status_code=303)
        if slug_taken(session, new_slug, user.id):
            session.add(user)
            session.commit()
            return RedirectResponse(url="/settings?slug_error=taken", status_code=303)
        retire_slug(session, user.id, user.public_slug)
        user.public_slug = new_slug

    session.add(user)
    session.commit()
    return RedirectResponse(url="/settings?saved=public", status_code=303)


# ── Organisation (tags / dossiers) ────────────────────────────────────────────

@router.post("/settings/organization")
async def save_organization(
    tags_enabled: Optional[str] = Form(None),
    folders_enabled: Optional[str] = Form(None),
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session, scope="function"),
):
    user.tags_enabled = tags_enabled is not None
    user.folders_enabled = folders_enabled is not None
    session.add(user)
    session.commit()
    return RedirectResponse(url="/settings?saved=organization", status_code=303)


# ── Clé API ───────────────────────────────────────────────────────────────────

@router.post("/settings/regen-key", dependencies=[Depends(rate_limit(10, 3600)), Depends(forbid_in_demo_dep)])
async def regen_own_key(
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session, scope="function"),
):
    set_new_api_key(user)
    session.add(user)
    session.commit()
    logger.info("user#%s regenerated their API key", user.id)
    return RedirectResponse(url="/settings?saved=api-key#api-key", status_code=303)


# ── QR code Android ───────────────────────────────────────────────────────────

@router.get("/settings/android-qr.png", dependencies=[Depends(forbid_in_demo_dep)])
async def android_qr(
    user: User = Depends(get_current_user),
):
    data = json.dumps({"server": cfg.base_url, "key": decrypt(user.api_key)})
    img = qrcode.make(data)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return Response(content=buf.getvalue(), media_type="image/png",
                    headers={"Cache-Control": "no-store"})


# ── Refresh métadonnées ────────────────────────────────────────────────────────

@router.post("/settings/refresh-metadata", dependencies=[Depends(rate_limit(2, 3600)), Depends(forbid_in_demo_dep)])
async def refresh_metadata(
    user: User = Depends(get_current_user),
):
    async def generate():
        with Session(db_engine) as session:
            rows = session.exec(
                select(Link.id, Link.url).where(
                    Link.user_id == user.id,
                    or_(
                        Link.thumbnail_url == None,
                        Link.thumbnail_url == "",
                        Link.description == None,
                        Link.description == "",
                    ),
                ).limit(500)
            ).all()
        candidates = [(r[0], r[1]) for r in rows]
        total = len(candidates)
        yield f"data: {json.dumps({'total': total, 'current': 0, 'updated': 0})}\n\n"
        updated = 0
        for i, (link_id, url) in enumerate(candidates):
            try:
                if await _fetch_and_update_meta(link_id, url):
                    updated += 1
            except Exception:
                logger.warning("Rafraîchissement du lien %s en échec", link_id, exc_info=True)
            yield f"data: {json.dumps({'total': total, 'current': i + 1, 'updated': updated})}\n\n"
        yield f"data: {json.dumps({'done': True, 'updated': updated})}\n\n"

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ── Import ────────────────────────────────────────────────────────────────────

@router.get("/settings/import", response_class=HTMLResponse)
async def import_form(
    request: Request,
    imported: Optional[int] = None,
    skipped: Optional[int] = None,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session, scope="function"),
):
    return templates.TemplateResponse(
        request,
        "settings/import.html",
        {
            "user": user,
            "imported": imported,
            "skipped": skipped,
            **sidebar_data(session, user.id),
        },
    )


@router.post("/settings/import", dependencies=[Depends(rate_limit(5, 3600)), Depends(forbid_in_demo_dep)])
async def import_links(
    request: Request,
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session, scope="function"),
):
    MAX = 10 * 1024 * 1024
    content = await file.read(MAX + 1)
    if len(content) > MAX:
        from fastapi import HTTPException
        raise HTTPException(status_code=413, detail="File too large (max 10 MB)")
    snippet = content[:512].lower()
    if b"<!doctype" not in snippet and b"<html" not in snippet and b"<dl" not in snippet and b"<a href" not in snippet:
        from fastapi import HTTPException
        raise HTTPException(status_code=400, detail="Unrecognised format, a Netscape HTML file is expected")
    user_id, bind = user.id, session.get_bind()
    session.close()
    new_links, skipped = await asyncio.to_thread(
        _import_bookmarks, bind, user_id, content.decode("utf-8", errors="replace"))

    if new_links:
        background_tasks.add_task(refresh_links_meta, new_links)

    return RedirectResponse(url=f"/settings/import?imported={len(new_links)}&skipped={skipped}", status_code=303)


# ── Purge FreshRSS ────────────────────────────────────────────────────────────

@router.post("/settings/purge-freshrss", dependencies=[Depends(rate_limit(3, 3600))])
async def purge_freshrss(
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session, scope="function"),
):
    config = session.exec(select(FreshRSSConfig).where(FreshRSSConfig.user_id == user.id)).first()
    if config:
        folder = freshrss_folder(session, config)
        config.folder_id = None
        if folder:
            session.execute(
                text("DELETE FROM link_tags WHERE link_id IN "
                     "(SELECT id FROM links WHERE folder_id = :fid AND user_id = :uid)"),
                {"fid": folder.id, "uid": user.id},
            )
            session.execute(
                text("DELETE FROM links WHERE user_id = :uid AND folder_id = :fid"),
                {"uid": user.id, "fid": folder.id},
            )
            # Les sous-dossiers remontent à la racine, comme à la suppression
            # d'un dossier : laissés en place, ils désignaient un parent
            # disparu, invisibles dans l'appli mobile et rattachés au premier
            # dossier qui réutiliserait cet identifiant.
            session.execute(
                text("UPDATE folders SET parent_id = NULL WHERE parent_id = :fid"),
                {"fid": folder.id},
            )
            session.delete(folder)
        config.synced_count = 0
        config.last_sync = None
        session.add(config)
    session.commit()
    return RedirectResponse(url="/settings?purged=freshrss", status_code=303)


# ── Rebuild FTS ───────────────────────────────────────────────────────────────

@router.post("/settings/rebuild-fts", dependencies=[Depends(rate_limit(3, 3600))])
def rebuild_fts(
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session, scope="function"),
):
    links = list(session.exec(without_reader(select(Link).where(Link.user_id == user.id))).all())
    session.execute(
        text("DELETE FROM fts_links WHERE rowid IN (SELECT id FROM links WHERE user_id = :uid)"),
        {"uid": user.id},
    )
    for link in links:
        tags = list(session.exec(
            select(Tag).join(LinkTagLink, LinkTagLink.tag_id == Tag.id)
            .where(LinkTagLink.link_id == link.id)
        ).all())
        refresh_link_fts(session, link, tags)
    session.commit()
    return RedirectResponse(url="/settings?fts_rebuilt=1", status_code=303)


# ── Purge tout ────────────────────────────────────────────────────────────────

@router.post("/settings/purge-all", dependencies=[Depends(rate_limit(1, 3600))])
async def purge_all(
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session, scope="function"),
):
    session.execute(text("DELETE FROM link_tags WHERE link_id IN (SELECT id FROM links WHERE user_id = :uid)"), {"uid": user.id})
    # L'index FTS est vidé par le déclencheur `links_ad`.
    session.execute(text("DELETE FROM links WHERE user_id = :uid"), {"uid": user.id})
    session.execute(text("DELETE FROM tags WHERE user_id = :uid"), {"uid": user.id})
    session.execute(text("DELETE FROM folders WHERE user_id = :uid"), {"uid": user.id})
    forget_freshrss_folder(session, user.id)
    session.commit()
    return RedirectResponse(url="/settings?purged=all", status_code=303)


# ── Export ────────────────────────────────────────────────────────────────────

@router.get("/settings/export", dependencies=[Depends(rate_limit(20, 3600))])
def export_links(
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session, scope="function"),
):
    links = list(session.exec(without_reader(
        select(Link).where(Link.user_id == user.id).order_by(Link.created_at.desc()))).all())
    folders = list(session.exec(select(Folder).where(Folder.user_id == user.id)).all())
    content = build_bookmarks(links, folders)
    filename = f"excerpta-export-{datetime.now(timezone.utc).strftime('%Y%m%d')}.html"
    return Response(
        content=content.encode("utf-8"),
        media_type="text/html",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ── Broken link checker ───────────────────────────────────────────────────────

_CHECKER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
    "Accept-Language": "fr,en;q=0.7",
}
_check_jobs: dict[int, dict] = {}  # user_id → {total, done, running}

# Codes ambigus (protection anti-bot probable) - ne pas marquer comme cassé
_AMBIGUOUS_CODES = {401, 403, 405, 406, 429}


class _Unverifiable(Exception):
    """URL que le serveur s'interdit de contacter : ni valide, ni cassée."""


async def _check_status(method: str, url: str) -> int:
    """Code de statut final, redirections revalidées saut par saut.

    Passe par `_safe_stream` plutôt que par une seconde implémentation locale de
    la même règle : le corps n'est jamais lu, seul le statut compte, et un
    vérificateur qui parcourt toute une collection n'a pas à télécharger les
    pages.
    """
    if not await _assert_public_url(url):
        if await hostname_exists(urlsplit(url).hostname or "") is False:
            raise ValueError("Unknown host")
        raise _Unverifiable("URL not checked (private address, non-standard port or DNS failure)")
    async with _safe_stream(method, url, timeout=10, headers=_CHECKER_HEADERS) as resp:
        return resp.status_code


async def _check_url(url: str) -> dict:
    """`broken` vaut None quand rien n'a pu être vérifié : une panne DNS ou un port
    non standard faisait passer des liens valides pour cassés, sur une page qui
    propose de tout supprimer."""
    try:
        status = await _check_status("HEAD", url)
        if status in _AMBIGUOUS_CODES or status >= 400:
            status = await _check_status("GET", url)
        broken = status >= 400 and status not in _AMBIGUOUS_CODES
        return {"status": status, "broken": broken, "error": None}
    except (_Unverifiable, _UnsafeRedirect) as e:
        return {"status": None, "broken": None, "error": str(e)[:100]}
    except Exception as e:
        # Le résolveur a pu tomber après la mise en cache du nom.
        unknown = await hostname_exists(urlsplit(url).hostname or "") is None
        return {"status": None, "broken": None if unknown else True, "error": str(e)[:100]}


# Vérifications simultanées, et durée maximale d'une vérification (HEAD puis
# GET éventuel), comptée à partir du moment où elle commence réellement.
_CHECK_CONCURRENCY = 5
_CHECK_TIMEOUT = 30


async def _run_check_background(user_id: int) -> None:
    _check_jobs[user_id] = {"total": 0, "done": 0, "running": True}
    try:
        with Session(db_engine) as s:
            link_ids = list(s.exec(select(Link.id).where(Link.user_id == user_id)).all())
        _check_jobs[user_id]["total"] = len(link_ids)
        sem = asyncio.Semaphore(_CHECK_CONCURRENCY)

        async def _check_one(lid: int):
            # Le délai ne s'applique qu'une fois le sémaphore obtenu. Posé
            # autour de l'attente, il comptait aussi le temps passé dans la
            # file : au-delà d'une centaine de liens, tous les suivants
            # expiraient sans avoir été vérifiés, et passaient pour faits.
            async with sem:
                with Session(db_engine) as s:
                    lk = s.get(Link, lid)
                    url = lk.url if lk and lk.user_id == user_id else None
                if url:
                    try:
                        result = await asyncio.wait_for(_check_url(url), timeout=_CHECK_TIMEOUT)
                    except asyncio.TimeoutError:
                        result = {"status": None, "broken": True, "error": "timeout"}
                    with Session(db_engine) as s:
                        lk2 = s.get(Link, lid)
                        # Lien supprimé puis id réattribué à un autre compte.
                        if lk2 and lk2.user_id == user_id and lk2.url == url:
                            lk2.is_broken = result["broken"]
                            lk2.check_status = result["status"]
                            lk2.last_checked_at = datetime.now(timezone.utc).replace(tzinfo=None)
                            s.add(lk2)
                            s.commit()
                    await asyncio.sleep(0.2)
                _check_jobs[user_id]["done"] += 1

        await asyncio.gather(*[_check_one(lid) for lid in link_ids])
    finally:
        _check_jobs[user_id]["running"] = False


def _count_links(session: Session, user_id: int, *conditions) -> int:
    """Nombre de liens du compte, compté en SQL.

    Compter avec `len(...all())` chargeait chaque lien complet (contenu lecteur
    et étiquettes compris), et la page de progression interroge ce compteur
    toutes les deux secondes pendant toute la vérification.
    """
    return session.exec(
        select(func.count()).select_from(Link).where(Link.user_id == user_id, *conditions)
    ).one()


@router.get("/settings/check-links/status")
async def check_links_status(
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session, scope="function"),
):
    job = _check_jobs.get(user.id, {"total": 0, "done": 0, "running": False})
    broken_count = _count_links(session, user.id, Link.is_broken == True)  # noqa: E712
    checked_count = _count_links(session, user.id, Link.last_checked_at != None)  # noqa: E711
    return {
        "total": job["total"],
        "done": job["done"],
        "running": job["running"],
        "broken_count": broken_count,
        "checked_count": checked_count,
    }


@router.get("/settings/check-links", response_class=HTMLResponse)
async def check_links_form(
    request: Request,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session, scope="function"),
):
    job = _check_jobs.get(user.id, {"total": 0, "done": 0, "running": False})
    broken = list(session.exec(without_reader(
        select(Link).where(Link.user_id == user.id, Link.is_broken == True))).all())  # noqa: E712
    checked_count = _count_links(session, user.id, Link.last_checked_at != None)  # noqa: E711
    total_count = _count_links(session, user.id)
    return templates.TemplateResponse(
        request,
        "settings/check_links.html",
        {
            "user": user,
            "job": job,
            "broken": broken,
            "checked_count": checked_count,
            "unverified_count": _count_links(
                session, user.id, Link.last_checked_at != None, Link.is_broken == None),  # noqa: E711
            "total_count": total_count,
            **sidebar_data(session, user.id),
        },
    )


@router.post("/settings/check-links", dependencies=[Depends(rate_limit(3, 3600)), Depends(forbid_in_demo_dep)])
async def check_links_run(
    user: User = Depends(get_current_user),
):
    if not _check_jobs.get(user.id, {}).get("running", False):
        # Réservé avant le lancement, comme `archive-all` : la tâche ne marque
        # elle-même son état qu'à son premier passage dans la boucle, et deux
        # POST rapprochés en lançaient deux.
        _check_jobs[user.id] = {"total": 0, "done": 0, "running": True}
        spawn(_run_check_background(user.id), name=f"check-links-{user.id}")
    return RedirectResponse("/settings/check-links", status_code=303)


# ── Archivage Wayback en masse ──────────────────────────────────────────────────
# La route unitaire POST /links/{id}/archive vit désormais dans routes/links.py
# (co-localisée avec _wayback_archive). Ici : archivage de tous les non-archivés.

# Comptes dont un archivage en masse est en cours. Sans ce garde-fou, chaque
# clic relançait une série complète en parallèle de la précédente : doublons
# chez Wayback, qui limite justement l'archivage anonyme.
_archive_running: set[int] = set()


async def _archive_all_job(user_id: int, link_ids: list[int]) -> None:
    try:
        await _archive_many(user_id, link_ids)
    finally:
        _archive_running.discard(user_id)


@router.post("/settings/archive-all",
             dependencies=[Depends(rate_limit(3, 3600)), Depends(forbid_in_demo_dep)])
async def archive_all(
    background_tasks: BackgroundTasks,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session, scope="function"),
):
    if user.id in _archive_running:
        pending = session.execute(
            text("SELECT COUNT(*) FROM links WHERE user_id = :uid AND archive_status = 'pending'"),
            {"uid": user.id},
        ).scalar()
        return RedirectResponse(url=f"/settings?archiving={pending}", status_code=303)
    unarchived = (Link.user_id == user.id, Link.archived_url.is_(None))
    ids = list(session.exec(select(Link.id).where(*unarchived)).all())
    session.execute(update(Link).where(*unarchived).values(archive_status="pending"))
    session.commit()
    if ids:
        _archive_running.add(user.id)
        background_tasks.add_task(_archive_all_job, user.id, ids)
    return RedirectResponse(url=f"/settings?archiving={len(ids)}", status_code=303)
