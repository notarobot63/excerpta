"""Non-régression du lot 2 de durcissement (notes de l'audit du 2026-11-06)."""
import asyncio

import httpx
import pytest
from fastapi import HTTPException

from app import demo
from app.config import settings
from app.models import Folder, Link, User
from app.ratelimit import _client_ip
from app.routes import folders as folders_mod
from app.routes import public as public_mod
from app.routes.links import net_guard
from app.routes.links import proxy as proxy_mod
from app.routes.oidc import _bind_issuer


def _user(session, sub):
    u = User(oidc_sub=sub, email=f"{sub}@exemple.fr", name=sub)
    session.add(u)
    session.commit()
    session.refresh(u)
    return u


# ── Redirections : 303 se suit en GET, sans le corps ───────────────────────────

def test_redirection_303_suivie_en_get_sans_corps(monkeypatch):
    vus = []

    def handler(req):
        vus.append((req.method, req.content))
        if req.url.path == "/login":
            return httpx.Response(303, headers={"location": "/ok"})
        return httpx.Response(200, content=b"ok")

    monkeypatch.setattr(net_guard, "_http_client", httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(net_guard, "_assert_public_url", lambda u: asyncio.sleep(0, True))
    monkeypatch.setattr(net_guard, "_assert_peer_public", lambda resp, url: None)
    asyncio.run(net_guard.safe_request("POST", "https://f.exemple/login", same_host_only=True,
                                       data={"Passwd": "secret"}))
    assert vus[0][0] == "POST" and b"secret" in vus[0][1]
    assert vus[1] == ("GET", b"")


# ── Page publique : 404 sans lien public ───────────────────────────────────────

def test_page_publique_absente_sans_lien_public(session):
    u = _user(session, "a")
    u.public_slug = "a"
    session.add(u)
    session.add(Link(user_id=u.id, url="https://x.exemple/", title="x", is_public=False))
    session.commit()
    with pytest.raises(HTTPException) as exc:
        public_mod._get_public_owner(session, "a")
    assert exc.value.status_code == 404
    session.add(Link(user_id=u.id, url="https://y.exemple/", title="y", is_public=True))
    session.commit()
    assert public_mod._get_public_owner(session, "a").id == u.id


# ── OIDC : compte lié à son émetteur ───────────────────────────────────────────

def test_compte_lie_a_son_emetteur():
    u = User(oidc_sub="s", oidc_iss="")
    assert _bind_issuer(u, "https://idp-a.exemple") is True   # ancien compte : liaison
    assert u.oidc_iss == "https://idp-a.exemple"
    assert _bind_issuer(u, "https://idp-a.exemple") is True
    assert _bind_issuer(u, "https://idp-b.exemple") is False  # autre fournisseur


# ── Réordonnancement des dossiers : types validés ──────────────────────────────

class _JsonReq:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


@pytest.mark.parametrize("body", [
    [{"id": "1", "parent_id": None, "sort_order": 0}],
    [{"id": 1, "parent_id": None, "sort_order": "2"}],
    {"id": 1},
])
def test_reordonnancement_refuse_les_types_invalides(session, body):
    u = _user(session, "a")
    session.add(Folder(user_id=u.id, name="F"))
    session.commit()
    with pytest.raises(HTTPException) as exc:
        asyncio.run(folders_mod.reorder_folders(_JsonReq(body), user=u, session=session))
    assert exc.value.status_code == 400


# ── Limitation de débit : un client IPv6 = son /64 ─────────────────────────────

class _ClientReq:
    def __init__(self, host):
        self.client = type("C", (), {"host": host})()


def test_ipv6_regroupe_par_64():
    a = _client_ip(_ClientReq("2001:db8:1:2::1"))
    b = _client_ip(_ClientReq("2001:db8:1:2:ffff::9"))
    assert a == b == "2001:db8:1:2::/64"
    assert _client_ip(_ClientReq("2001:db8:1:3::1")) != a
    assert _client_ip(_ClientReq("203.0.113.7")) == "203.0.113.7"


# ── Proxy d'images : un visiteur de démo limité à ses propres liens ────────────

def test_proxy_demo_refuse_une_image_hors_de_ses_liens(session, monkeypatch):
    previous = settings.demo_mode
    settings.demo_mode = True
    try:
        visiteur = demo.create_demo_space(session)
        with pytest.raises(HTTPException) as exc:
            asyncio.run(proxy_mod.proxy_image(None, "https://ailleurs.exemple/i.png",
                                              user=visiteur, session=session))
        assert exc.value.status_code == 404
    finally:
        settings.demo_mode = previous
