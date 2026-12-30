from fastapi import APIRouter, BackgroundTasks, Body, Depends, Header, HTTPException, Path, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, or_, text
from sqlmodel import Session, select
from datetime import datetime, timezone
from typing import List, Optional

from ..database import get_session
from ..models import Folder, Link, LinkTagLink, Tag, User
from ..ratelimit import rate_limit
from ..utils import build_folder_tree, descendant_folder_ids, ids_with_reader, resolve_api_user, without_reader
from ..demo import assert_link_quota
from ..limits import MAX_QUERY_LEN
from .links import (MAX_DESC_LEN, MAX_TAGS_PER_LINK, _fetch_meta,
                    _fts_escape, _safe_url, create_link, extract_and_store_reader)

router = APIRouter(prefix="/api/v1")

_api_rate_limit = rate_limit(calls=60, period_seconds=60)


async def _get_api_user(
    request: Request,
    x_api_key: Optional[str] = Header(None, alias="X-API-Key"),
    session: Session = Depends(get_session, scope="function"),
) -> User:
    if not x_api_key:
        raise HTTPException(status_code=401, detail="Authentication required")
    await _api_rate_limit(request)
    user = resolve_api_user(session, x_api_key)
    if not user:
        raise HTTPException(status_code=401, detail="Invalid API key")
    return user


@router.get("/me")
async def api_me(user: User = Depends(_get_api_user)):
    return {
        "id": user.id,
        "name": user.name,
        "tags_enabled": user.tags_enabled,
        "folders_enabled": user.folders_enabled,
    }


class LinkIn(BaseModel):
    url: str
    title: str = Field("", max_length=500)
    description: str = Field("", max_length=MAX_DESC_LEN)
    note: str = Field("", max_length=50_000)
    tags: List[str] = []
    folder_id: Optional[int] = None
    is_public: bool = False


@router.post("/links", status_code=201)
async def api_add_link(
    body: LinkIn,
    background_tasks: BackgroundTasks,
    user: User = Depends(_get_api_user),
    session: Session = Depends(get_session, scope="function"),
):
    if not _safe_url(body.url):
        raise HTTPException(status_code=400, detail="Invalid URL")
    assert_link_quota(session, user.id)

    validated_folder_id: Optional[int] = None
    if body.folder_id is not None:
        folder = session.exec(
            select(Folder).where(Folder.user_id == user.id, Folder.id == body.folder_id)
        ).first()
        validated_folder_id = body.folder_id if folder else None

    link, _ = create_link(
        session,
        background_tasks,
        user_id=user.id,
        url=body.url,
        title=body.title,
        description=body.description,
        note=body.note,
        is_public=body.is_public,
        folder_id=validated_folder_id,
        # La virgule sépare les étiquettes partout ailleurs (formulaire, export).
        tag_names=[t.strip() for raw in body.tags for t in raw.split(",") if t.strip()],
    )

    return {"id": link.id, "url": link.url, "title": link.title}


@router.get("/fetch-meta", dependencies=[Depends(rate_limit(30, 60))])
async def api_fetch_meta(
    url: str,
    user: User = Depends(_get_api_user),
    session: Session = Depends(get_session, scope="function"),
):
    """Équivalent mobile (auth X-API-Key) de /api/fetch-meta (auth session web)."""
    session.close()  # connexion rendue avant l'appel réseau, comme côté web
    return await _fetch_meta(url)


@router.get("/links")
def api_list_links(
    q: Optional[str] = Query(default=None),
    tag: Optional[str] = Query(default=None),
    group_id: Optional[int] = Query(default=None),
    page: int = Query(default=1, ge=1),
    per_page: int = Query(default=30, ge=1, le=100),
    user: User = Depends(_get_api_user),
    session: Session = Depends(get_session, scope="function"),
):
    q = q[:MAX_QUERY_LEN] if q else q
    stmt = select(Link).where(Link.user_id == user.id)

    if tag:
        tag_obj = session.exec(
            select(Tag).where(Tag.user_id == user.id, Tag.name == tag.lower())
        ).first()
        if not tag_obj:
            return {"links": [], "total": 0, "page": page, "per_page": per_page, "total_pages": 1}
        stmt = (
            select(Link)
            .join(LinkTagLink, LinkTagLink.link_id == Link.id)
            .where(Link.user_id == user.id, LinkTagLink.tag_id == tag_obj.id)
        )
    elif group_id:
        all_fldrs = list(session.exec(select(Folder).where(Folder.user_id == user.id)).all())
        fids = descendant_folder_ids(all_fldrs, group_id)
        stmt = select(Link).where(Link.user_id == user.id, Link.folder_id.in_(fids))

    if q:
        escaped = _fts_escape(q)
        try:
            # Restriction à l'utilisateur dans la requête, cf. le même motif
            # dans routes/links/crud.py : filtrer en Python ramenait les
            # identifiants de tous les comptes.
            fts_rows = session.execute(
                text(
                    "SELECT fts_links.rowid FROM fts_links"
                    " JOIN links ON links.id = fts_links.rowid"
                    " WHERE fts_links MATCH :q AND links.user_id = :uid"
                    " ORDER BY rank"
                ),
                {"q": escaped, "uid": user.id},
            ).fetchall()
            fts_ids = [r[0] for r in fts_rows]
            stmt = stmt.where(Link.id.in_(fts_ids)) if fts_ids else stmt.where(Link.id < 0)
        except Exception:
            stmt = stmt.where(or_(*(c.icontains(q, autoescape=True)
                                    for c in (Link.title, Link.description, Link.url))))

    stmt = stmt.order_by(Link.created_at.desc())

    total = session.execute(select(func.count()).select_from(stmt.subquery())).scalar_one()
    links = session.exec(without_reader(stmt.offset((page - 1) * per_page).limit(per_page))).all()
    reader_ids = ids_with_reader(session, links)

    return {
        "links": [
            {
                "id": lnk.id,
                "url": lnk.url,
                "title": lnk.title,
                "description": lnk.description,
                "favicon_url": lnk.favicon_url,
                "thumbnail_url": lnk.thumbnail_url,
                "note": lnk.note,
                "is_public": lnk.is_public,
                "archived_url": lnk.archived_url,
                "archive_status": lnk.archive_status,
                "is_broken": lnk.is_broken,
                "check_status": lnk.check_status,
                "has_reader": lnk.id in reader_ids and not lnk.reader_failed,
                "created_at": lnk.created_at.isoformat(),
                "tags": [t.name for t in lnk.tags],
            }
            for lnk in links
        ],
        "total": total,
        "page": page,
        "per_page": per_page,
        "total_pages": max(1, (total + per_page - 1) // per_page),
    }


@router.get("/tags")
async def api_list_tags(
    user: User = Depends(_get_api_user),
    session: Session = Depends(get_session, scope="function"),
):
    rows = session.execute(
        text("""
            SELECT t.name, COUNT(lt.link_id) AS cnt
            FROM tags t
            LEFT JOIN link_tags lt ON lt.tag_id = t.id
            WHERE t.user_id = :uid
            GROUP BY t.id, t.name
            ORDER BY t.name
        """),
        {"uid": user.id},
    ).fetchall()
    return {"tags": [{"name": r[0], "count": r[1]} for r in rows]}


@router.get("/folders")
async def api_list_folders(
    user: User = Depends(_get_api_user),
    session: Session = Depends(get_session, scope="function"),
):
    folders = list(session.exec(select(Folder).where(Folder.user_id == user.id)).all())
    counts = dict(session.execute(
        text(
            "SELECT folder_id, COUNT(*) FROM links"
            " WHERE user_id = :uid AND folder_id IS NOT NULL GROUP BY folder_id"
        ),
        {"uid": user.id},
    ).fetchall())
    # Même parcours que la barre latérale web : un dossier dont le parent a
    # disparu est rattaché à la racine au lieu de manquer à l'appli mobile.
    return {"folders": [
        {"id": f.id, "name": f.name, "parent_id": f.parent_id, "sort_order": f.sort_order,
         "count": counts.get(f.id, 0), "depth": depth}
        for f, depth in build_folder_tree(folders)
    ]}


@router.get("/groups")
async def api_list_groups_compat(
    user: User = Depends(_get_api_user),
    session: Session = Depends(get_session, scope="function"),
):
    """Alias de compatibilité → /api/v1/folders"""
    return await api_list_folders(user=user, session=session)


class LinkPatch(BaseModel):
    is_public: Optional[bool] = None


@router.patch("/links/{link_id}")
async def api_patch_link(
    link_id: int = Path(..., ge=1),
    body: LinkPatch = Body(...),
    user: User = Depends(_get_api_user),
    session: Session = Depends(get_session, scope="function"),
):
    link = session.exec(
        select(Link).where(Link.id == link_id, Link.user_id == user.id)
    ).first()
    if not link:
        raise HTTPException(status_code=404, detail="Lien introuvable")
    if body.is_public is not None:
        link.is_public = body.is_public
    session.add(link)
    session.commit()
    return {"id": link.id, "is_public": link.is_public}


@router.get("/links/{link_id}/reader")
async def api_link_reader(
    link_id: int = Path(..., ge=1),
    user: User = Depends(_get_api_user),
    session: Session = Depends(get_session, scope="function"),
):
    link = session.exec(
        select(Link).where(Link.id == link_id, Link.user_id == user.id)
    ).first()
    if not link:
        raise HTTPException(status_code=404, detail="Lien introuvable")
    # Extraction paresseuse : si le reader n'a jamais été généré (lien ajouté
    # avant la feature, ou jamais ouvert côté web), on l'extrait à la volée -
    # même comportement que la vue lecteur web (links.read_link).
    if not link.reader_html:
        link = await extract_and_store_reader(session, link)
    if not link.reader_html:
        raise HTTPException(status_code=404, detail="Reader view unavailable")
    return {
        "id": link.id,
        "reader_title": link.reader_title or link.title,
        "reader_html": link.reader_html,
        "reader_extracted_at": link.reader_extracted_at.isoformat()
        if link.reader_extracted_at
        else None,
    }


@router.delete("/links/{link_id}", status_code=204)
async def api_delete_link(
    link_id: int = Path(..., ge=1),
    user: User = Depends(_get_api_user),
    session: Session = Depends(get_session, scope="function"),
):
    link = session.exec(
        select(Link).where(Link.id == link_id, Link.user_id == user.id)
    ).first()
    if not link:
        raise HTTPException(status_code=404, detail="Lien introuvable")
    item_id = link.freshrss_item_id
    session.delete(link)
    session.commit()
    from .freshrss import unstar_in_background  # import tardif : freshrss importe ce module
    unstar_in_background(session, user.id, [item_id])
