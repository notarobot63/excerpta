import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import text
from sqlmodel import Session

from ..auth import get_admin_user
from ..config import settings as cfg
from ..database import get_session
from ..models import User
from ..ratelimit import rate_limit
from ..templates_cfg import templates
from ..utils import retire_slug, set_new_api_key, sidebar_data

_log = logging.getLogger("excerpta.admin")

router = APIRouter(prefix="/admin")


def _bookmarklet(base_url: str) -> str:
    return (
        "javascript:(function(){"
        f"window.open('{base_url}/links/add?url='+encodeURIComponent(window.location.href)"
        "+'&title='+encodeURIComponent(document.title),'_blank')"
        "})();"
    )


def _db_size_mb(session: Session) -> str:
    try:
        pages = session.execute(text("PRAGMA page_count")).scalar()
        size = session.execute(text("PRAGMA page_size")).scalar()
        mb = (pages * size) / (1024 * 1024)
        return f"{mb:.1f} Mo"
    except Exception:
        return "?"


# ── Dashboard ─────────────────────────────────────────────────────────────────

@router.get("/", response_class=HTMLResponse)
async def dashboard(
    request: Request,
    admin: User = Depends(get_admin_user),
    session: Session = Depends(get_session, scope="function"),
):
    stats = {
        "users": session.execute(text("SELECT COUNT(*) FROM users")).scalar(),
        "links": session.execute(text("SELECT COUNT(*) FROM links")).scalar(),
        "tags":  session.execute(text("SELECT COUNT(*) FROM tags")).scalar(),
        "folders": session.execute(text("SELECT COUNT(*) FROM folders")).scalar(),
        "db_size": _db_size_mb(session),
        "last_link": session.execute(
            text("SELECT MAX(created_at) FROM links")
        ).scalar(),
    }
    recent = session.execute(
        text("""
            SELECT l.title, l.url, u.name, l.created_at
            FROM links l JOIN users u ON u.id = l.user_id
            ORDER BY l.created_at DESC LIMIT 10
        """)
    ).fetchall()
    return templates.TemplateResponse(request, "admin/dashboard.html", {
        "user": admin,
        "stats": stats, "recent": recent,
        **sidebar_data(session, admin.id),
    })


# ── Users list ────────────────────────────────────────────────────────────────

@router.get("/users", response_class=HTMLResponse)
async def users_list(
    request: Request,
    admin: User = Depends(get_admin_user),
    session: Session = Depends(get_session, scope="function"),
):
    # Sous-requêtes et non deux LEFT JOIN : joindre liens et étiquettes au même
    # utilisateur multipliait les lignes (liens × étiquettes) avant le
    # COUNT(DISTINCT), soit des millions pour une collection fournie.
    rows = session.execute(text("""
        SELECT u.id, u.name, u.email, u.is_admin, u.is_active, u.created_at,
               (SELECT COUNT(*) FROM links l WHERE l.user_id = u.id) AS link_count,
               (SELECT COUNT(*) FROM tags t WHERE t.user_id = u.id) AS tag_count,
               (SELECT MAX(l.created_at) FROM links l WHERE l.user_id = u.id) AS last_link_at
        FROM users u
        ORDER BY u.created_at
    """)).fetchall()
    return templates.TemplateResponse(request, "admin/users.html", {
        "user": admin, "rows": rows,
        **sidebar_data(session, admin.id),
    })


# ── User detail ───────────────────────────────────────────────────────────────

@router.get("/users/{uid}", response_class=HTMLResponse)
async def user_detail(
    request: Request,
    uid: int,
    admin: User = Depends(get_admin_user),
    session: Session = Depends(get_session, scope="function"),
):
    target = session.get(User, uid)
    if not target:
        raise HTTPException(status_code=404)
    stats = {
        "links":  session.execute(text("SELECT COUNT(*) FROM links  WHERE user_id=:id"), {"id": uid}).scalar(),
        "tags":   session.execute(text("SELECT COUNT(*) FROM tags   WHERE user_id=:id"), {"id": uid}).scalar(),
        "folders": session.execute(text("SELECT COUNT(*) FROM folders WHERE user_id=:id"), {"id": uid}).scalar(),
    }
    recent_links = session.execute(
        text("SELECT title, url, created_at FROM links WHERE user_id=:id ORDER BY created_at DESC LIMIT 5"),
        {"id": uid},
    ).fetchall()
    bm = _bookmarklet(cfg.base_url)
    admin_count = session.execute(text("SELECT COUNT(*) FROM users WHERE is_admin=1")).scalar()
    return templates.TemplateResponse(request, "admin/user_detail.html", {
        "user": admin,
        "target": target, "stats": stats,
        "recent_links": recent_links,
        "bookmarklet": bm,
        "admin_count": admin_count,
        **sidebar_data(session, admin.id),
    })


# ── Actions ───────────────────────────────────────────────────────────────────

_admin_post_rl = [Depends(rate_limit(30, 3600))]


@router.post("/users/{uid}/toggle-active", dependencies=_admin_post_rl)
async def toggle_active(
    uid: int,
    admin: User = Depends(get_admin_user),
    session: Session = Depends(get_session, scope="function"),
):
    target = session.get(User, uid)
    if not target:
        raise HTTPException(status_code=404)
    if target.id == admin.id:
        raise HTTPException(status_code=400, detail="You cannot disable your own account")
    target.is_active = not target.is_active
    target.session_version += 1  # invalide les sessions actives
    if not target.is_active:
        # La clé API aussi : à la réactivation, l'ancienne redevenait valable.
        set_new_api_key(target)
    session.add(target)
    session.commit()
    _log.info("admin#%s toggled active for user#%s → %s", admin.id, uid, target.is_active)
    return RedirectResponse(url=f"/admin/users/{uid}", status_code=303)


@router.post("/users/{uid}/toggle-admin", dependencies=_admin_post_rl)
async def toggle_admin(
    uid: int,
    admin: User = Depends(get_admin_user),
    session: Session = Depends(get_session, scope="function"),
):
    target = session.get(User, uid)
    if not target:
        raise HTTPException(status_code=404)
    if target.id == admin.id:
        raise HTTPException(status_code=400, detail="You cannot revoke your own admin rights")
    admin_count = session.execute(text("SELECT COUNT(*) FROM users WHERE is_admin=1")).scalar()
    if target.is_admin and admin_count <= 1:
        raise HTTPException(status_code=400, detail="At least one administrator must remain")
    target.is_admin = not target.is_admin
    target.admin_revoked = not target.is_admin
    target.session_version += 1  # invalide les sessions actives
    session.add(target)
    session.commit()
    _log.info("admin#%s toggled admin for user#%s → %s", admin.id, uid, target.is_admin)
    return RedirectResponse(url=f"/admin/users/{uid}", status_code=303)


@router.post("/users/{uid}/regen-key", dependencies=_admin_post_rl)
async def regen_key(
    uid: int,
    admin: User = Depends(get_admin_user),
    session: Session = Depends(get_session, scope="function"),
):
    target = session.get(User, uid)
    if not target:
        raise HTTPException(status_code=404)
    set_new_api_key(target)
    session.add(target)
    session.commit()
    _log.info("admin#%s regenerated API key for user#%s", admin.id, uid)
    return RedirectResponse(url=f"/admin/users/{uid}", status_code=303)


@router.post("/users/{uid}/delete", dependencies=_admin_post_rl)
async def delete_user(
    uid: int,
    admin: User = Depends(get_admin_user),
    session: Session = Depends(get_session, scope="function"),
):
    target = session.get(User, uid)
    if not target:
        raise HTTPException(status_code=404)
    if target.id == admin.id:
        raise HTTPException(status_code=400, detail="You cannot delete your own account")
    target_name = target.name
    retire_slug(session, uid, target.public_slug)
    session.flush()
    # Cascade manuelle dans l'ordre des dépendances FK. L'index FTS suit par
    # le déclencheur `links_ad`.
    session.execute(text("DELETE FROM link_tags   WHERE link_id IN (SELECT id FROM links WHERE user_id=:id)"), {"id": uid})
    session.execute(text("UPDATE links SET folder_id = NULL WHERE user_id=:id"), {"id": uid})
    session.execute(text("DELETE FROM links       WHERE user_id=:id"), {"id": uid})
    session.execute(text("DELETE FROM tags        WHERE user_id=:id"), {"id": uid})
    session.execute(text("DELETE FROM folders      WHERE user_id=:id"), {"id": uid})
    # Contient l'URL, l'identifiant et le jeton (chiffré) FreshRSS du compte, et
    # référence users.id : oublié ici, il survivait à la suppression du compte.
    session.execute(text("DELETE FROM freshrss_configs WHERE user_id=:id"), {"id": uid})
    session.execute(text("DELETE FROM feed_import_configs WHERE user_id=:id"), {"id": uid})
    session.execute(text("DELETE FROM users       WHERE id=:id"), {"id": uid})
    session.commit()
    # État en mémoire indexé par users.id : un compte qui réutiliserait cet id
    # verrait sinon la progression de l'ancien et ses propres tâches bloquées.
    from .settings import _archive_running, _check_jobs
    _check_jobs.pop(uid, None)
    _archive_running.discard(uid)
    _log.warning("admin#%s deleted user#%s (%s) and all their data", admin.id, uid, target_name)
    return RedirectResponse(url="/admin/users", status_code=303)
