from collections import defaultdict
from typing import Any, List, Optional

from fastapi import APIRouter, Body, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlmodel import Session, select

from ..auth import get_current_user
from ..database import get_session
from ..demo import demo_rate_limit
from ..models import Folder, FreshRSSConfig, User
from ..templates_cfg import templates
from ..limits import MAX_FOLDER_DEPTH, MAX_FOLDER_NAME_LEN, MAX_FOLDERS
from ..utils import creates_cycle, folder_alpha_key, parse_id, sidebar_data
from .freshrss import forget_freshrss_folder, freshrss_folder, unstar_in_background

router = APIRouter()


class RenameFolderBody(BaseModel):
    name: str


def _validate_name(raw: str) -> str:
    """Nom de dossier non vide, espaces de bordure retirés.

    Le champ porte `required` côté formulaire, mais rien ne validait un envoi
    direct : on pouvait créer un dossier sans nom, invisible dans la barre
    latérale, alors que le renommage refusait déjà le vide.
    """
    name = (raw or "").strip()
    if not name:
        raise HTTPException(status_code=422, detail="Empty name")
    if len(name) > MAX_FOLDER_NAME_LEN:
        raise HTTPException(status_code=422, detail="Name too long")
    return name


def _rename(session: Session, folder: Folder, new_name: str) -> None:
    """Renomme un dossier, en reportant le nom sur la config FreshRSS s'il
    s'agit du dossier d'import : le champ des réglages reste ainsi fidèle, et
    une config encore repérée par son nom ne perd pas son dossier."""
    config = session.exec(
        select(FreshRSSConfig).where(FreshRSSConfig.user_id == folder.user_id)
    ).first()
    if config:
        tracked = freshrss_folder(session, config)
        if tracked and tracked.id == folder.id:
            config.group_name = new_name
            config.folder_id = folder.id
            session.add(config)
    folder.name = new_name


def _parent_map(session: Session, user_id: int) -> dict:
    """id de dossier -> id du parent, pour tous les dossiers d'un utilisateur."""
    return {
        f.id: f.parent_id
        for f in session.exec(select(Folder).where(Folder.user_id == user_id)).all()
    }


def _validate_parent(session: Session, parent_id: Optional[int], user_id: int, exclude_id: Optional[int] = None) -> Optional[int]:
    """Parent acceptable, ou None : il doit exister, appartenir à l'utilisateur,
    et ne pas fermer de boucle avec le dossier déplacé."""
    if not parent_id:
        return None
    if parent_id == exclude_id:
        return None
    parent = session.get(Folder, parent_id)
    if not parent or parent.user_id != user_id:
        return None
    if exclude_id is not None and creates_cycle(_parent_map(session, user_id), exclude_id, parent_id):
        return None
    return parent_id


@router.get("/folders", response_class=HTMLResponse)
async def list_folders(
    request: Request,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session, scope="function"),
):
    sd = sidebar_data(session, user.id)
    return templates.TemplateResponse(
        request,
        "folders/list.html",
        {"user": user, **sd},
    )


@router.get("/folders/add", response_class=HTMLResponse)
async def add_form(
    request: Request,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session, scope="function"),
):
    sd = sidebar_data(session, user.id)
    return templates.TemplateResponse(
        request,
        "folders/form.html",
        {"folder": None, **sd, "user": user},
    )


# Débit limité en démo : le contrat de `app/demo.py` plafonne ce que dépose un
# visiteur, et rien ne bornait le nombre de dossiers créés.
@router.post("/folders/add", dependencies=[Depends(demo_rate_limit(60, 3600))])
async def add_folder(
    name: str = Form(...),
    is_public: Optional[str] = Form(default=None),
    parent_id: Optional[str] = Form(default=None),
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session, scope="function"),
):
    name = _validate_name(name)
    pid = _validate_parent(session, parse_id(parent_id), user.id)
    parents = _parent_map(session, user.id)
    if len(parents) >= MAX_FOLDERS:
        raise HTTPException(status_code=400, detail=f"Limit of {MAX_FOLDERS} folders reached")
    depth, ancestor = 0, pid
    while ancestor is not None and depth < MAX_FOLDER_DEPTH:
        depth, ancestor = depth + 1, parents.get(ancestor)
    if depth >= MAX_FOLDER_DEPTH:
        raise HTTPException(status_code=400, detail="Folders are nested too deeply")
    # sort_order = dernier parmi les frères
    siblings = list(session.exec(
        select(Folder).where(Folder.user_id == user.id, Folder.parent_id == pid)
    ).all())
    next_order = max((f.sort_order for f in siblings), default=-1) + 1
    folder = Folder(
        user_id=user.id,
        name=name,
        is_public=is_public is not None,
        parent_id=pid,
        sort_order=next_order,
    )
    session.add(folder)
    session.commit()
    return RedirectResponse(url="/folders", status_code=303)


@router.get("/folders/{folder_id}/edit", response_class=HTMLResponse)
async def edit_form(
    request: Request,
    folder_id: int,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session, scope="function"),
):
    folder = session.get(Folder, folder_id)
    if not folder or folder.user_id != user.id:
        raise HTTPException(status_code=404)
    sd = sidebar_data(session, user.id)
    return templates.TemplateResponse(
        request,
        "folders/form.html",
        {"folder": folder, **sd, "user": user},
    )


@router.post("/folders/{folder_id}/edit")
async def edit_folder(
    folder_id: int,
    name: str = Form(...),
    is_public: Optional[str] = Form(default=None),
    parent_id: Optional[str] = Form(default=None),
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session, scope="function"),
):
    folder = session.get(Folder, folder_id)
    if not folder or folder.user_id != user.id:
        raise HTTPException(status_code=404)
    # Validé avant toute écriture, comme à la création : un envoi refusé ne
    # doit rien laisser derrière lui.
    new_name = _validate_name(name)
    pid = parse_id(parent_id)
    _rename(session, folder, new_name)
    folder.is_public = is_public is not None
    folder.parent_id = _validate_parent(session, pid, user.id, exclude_id=folder_id)
    session.add(folder)
    session.commit()
    return RedirectResponse(url="/folders", status_code=303)


@router.post("/folders/{folder_id}/rename")
async def rename_folder(
    folder_id: int,
    body: RenameFolderBody,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session, scope="function"),
):
    folder = session.get(Folder, folder_id)
    if not folder or folder.user_id != user.id:
        raise HTTPException(status_code=404)
    new_name = _validate_name(body.name)
    _rename(session, folder, new_name)
    session.add(folder)
    session.commit()
    return JSONResponse({"ok": True, "new_name": new_name})


@router.post("/folders/sort-alpha")
async def sort_folders_alpha(
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session, scope="function"),
):
    """Réordonne les dossiers A→Z par groupe de frères (action ponctuelle)."""
    folders = list(session.exec(select(Folder).where(Folder.user_id == user.id)).all())
    groups: dict = defaultdict(list)
    for f in folders:
        groups[f.parent_id].append(f)
    for siblings in groups.values():
        siblings.sort(key=lambda f: folder_alpha_key(f.name))
        for i, f in enumerate(siblings):
            f.sort_order = i
            session.add(f)
    session.commit()
    return JSONResponse({"ok": True})


@router.post("/folders/{folder_id}/delete")
async def delete_folder(
    folder_id: int,
    delete_links: str = Form("0"),
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session, scope="function"),
):
    folder = session.get(Folder, folder_id)
    if not folder or folder.user_id != user.id:
        raise HTTPException(status_code=404)
    item_ids: list = []
    if delete_links == "1":
        item_ids = [r[0] for r in session.execute(
            text("SELECT freshrss_item_id FROM links WHERE folder_id = :id AND user_id = :uid"),
            {"id": folder_id, "uid": user.id})]
        # Associations d'abord : `link_tags` référence `links` sans cascade, et
        # un seul lien étiqueté faisait échouer la suppression (contrainte de
        # clé étrangère, erreur 500). L'index FTS suit par le déclencheur.
        session.execute(text("DELETE FROM link_tags WHERE link_id IN "
                             "(SELECT id FROM links WHERE folder_id = :id AND user_id = :uid)"),
                        {"id": folder_id, "uid": user.id})
        session.execute(text("DELETE FROM links WHERE folder_id = :id AND user_id = :uid"),
                        {"id": folder_id, "uid": user.id})
    else:
        session.execute(text("UPDATE links SET folder_id = NULL WHERE folder_id = :id AND user_id = :uid"),
                        {"id": folder_id, "uid": user.id})
    # Les sous-dossiers remontent à la racine
    session.execute(text("UPDATE folders SET parent_id = NULL WHERE parent_id = :id"),
                    {"id": folder_id})
    forget_freshrss_folder(session, user.id, {folder_id})
    session.delete(folder)
    session.commit()
    unstar_in_background(session, user.id, item_ids)
    return RedirectResponse(url="/folders", status_code=303)


class _ReorderItem(BaseModel):
    model_config = ConfigDict(strict=True)
    id: int
    parent_id: Optional[int] = None
    sort_order: int = 0


@router.post("/folders/reorder")
async def reorder_folders(
    # Corps en paramètre : lu avant l'ouverture de la session (voir bulk_delete_links).
    items: Any = Body(),
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session, scope="function"),
):
    """Reçoit [{id, parent_id, sort_order}, ...] et met à jour la position et le parent."""
    try:
        body = [_ReorderItem.model_validate(i).model_dump() for i in items]
    except (ValueError, TypeError):
        # Types non validés : un id en chaîne contournait creates_cycle et un
        # sort_order en chaîne cassait l'affichage de l'arborescence (500).
        raise HTTPException(status_code=400)
    if len(body) > MAX_FOLDERS * 2:  # une collection antérieure au plafond reste réordonnable
        raise HTTPException(status_code=400, detail="Too many folders")
    # Le graphe est tenu à jour au fil des items : chaque rattachement est
    # validé contre l'état déjà accepté, ce qui interdit qu'une paire d'entrées
    # du même envoi (A sous B puis B sous A) referme une boucle.
    folders = {f.id: f for f in session.exec(select(Folder).where(Folder.user_id == user.id)).all()}
    parents = {f.id: f.parent_id for f in folders.values()}
    for item in body:
        fid = item.get("id")
        new_parent = item.get("parent_id")  # None ou int
        new_order = item.get("sort_order", 0)
        folder = folders.get(fid)
        if not folder:
            continue
        # Valider le parent si fourni
        if new_parent is not None and (
                new_parent not in folders or creates_cycle(parents, fid, new_parent)):
            new_parent = None
        folder.parent_id = new_parent
        folder.sort_order = new_order
        parents[fid] = new_parent
        session.add(folder)
    session.commit()
    return JSONResponse({"ok": True})
