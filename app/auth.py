from fastapi import Depends, HTTPException, Request
from sqlmodel import Session

from .database import get_session
from .models import User


class NotAuthenticated(Exception):
    pass


async def get_current_user(request: Request, session: Session = Depends(get_session, scope="function")) -> User:
    user_id = request.session.get("user_id")
    if not user_id:
        raise NotAuthenticated()
    user = session.get(User, user_id)
    # Un cookie qui désigne un compte disparu (espace de démo purgé) ou désactivé
    # doit être vidé : sinon /demo croit le visiteur connecté, le renvoie sur /,
    # qui échoue de nouveau ici, et le navigateur boucle sur les redirections.
    if not user or not user.is_active:
        request.session.clear()
        raise NotAuthenticated()
    # `sub` lie le cookie à l'identité : SQLite réattribue l'id d'un compte supprimé,
    # l'ancien cookie authentifierait sinon le compte suivant (audit 11-06, constat 1).
    if (request.session.get("session_version") != user.session_version
            or request.session.get("sub") != user.oidc_sub):
        request.session.clear()
        raise NotAuthenticated()
    return user


async def get_admin_user(user: User = Depends(get_current_user)) -> User:
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="Administrator access only")
    return user
