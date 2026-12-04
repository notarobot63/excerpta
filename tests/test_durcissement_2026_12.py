"""Non-régression du lot 1 de durcissement (notes de l'audit du 2026-11-06).

Le changement de langue sur session révoquée et la rotation du jeton CSRF à
l'entrée en démo sont couverts dans test_demo_mode.py.
"""
import asyncio
import logging
import socket
import sqlite3
import threading
import time

import httpx
from fastapi import HTTPException
from sqlmodel import Session, select

from app import csrf, demo
from app.config import Settings, settings
from app.models import FreshRSSConfig, Link, User
from app.routes import admin as admin_mod
from app.routes import freshrss as freshrss_mod
from app.routes import settings as settings_mod
from app.routes.links import crud as crud_mod
from app.routes.links import net_guard
from app.routes.links import reader as reader_mod


def _user(session, sub, admin=False):
    u = User(oidc_sub=sub, email=f"{sub}@exemple.fr", name=sub, is_admin=admin)
    session.add(u)
    session.commit()
    session.refresh(u)
    return u


# ── Mode lecture : readability hors de la boucle d'événements ──────────────────

def test_lecture_analysee_dans_un_thread(monkeypatch):
    seen = {}

    def _spy(html, final_url):
        seen["thread"] = threading.current_thread() is not threading.main_thread()
        return {"title": "t", "html": "<p>x</p>"}

    monkeypatch.setattr(reader_mod, "_parse_reader", _spy)
    monkeypatch.setattr(reader_mod, "_assert_public_url", lambda u: asyncio.sleep(0, True))
    monkeypatch.setattr(net_guard, "_http_client", httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, content=b"<p>x</p>", headers={"content-type": "text/html"}))))
    assert asyncio.run(reader_mod._extract_reader("https://exemple.test/")) == {"title": "t", "html": "<p>x</p>"}
    assert seen["thread"] is True


# ── Recherche : AND, OR, NOT restent des mots ──────────────────────────────────

def test_fts_mots_cles_traites_comme_des_mots():
    q = crud_mod._fts_escape("rock and roll")
    con = sqlite3.connect(":memory:")
    con.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
    con.executemany("INSERT INTO t VALUES (?)", [("rock and roll",), ("rock",)])
    assert con.execute("SELECT x FROM t WHERE t MATCH ?", (q,)).fetchall() == [("rock and roll",)]


# ── CSRF : un jeton non ASCII donne 403, pas 500 ──────────────────────────────

class _Req:
    method = "POST"

    class url:
        path = "/links/1/delete"

    def __init__(self, token):
        self.session = {"csrf_token": "a" * 64}
        self.headers = {"X-CSRF-Token": token}

    async def form(self):
        return {"csrf_token": "é"}


def test_csrf_non_ascii_refuse_en_403():
    try:
        asyncio.run(csrf.csrf_protect(_Req("jéton")))
    except HTTPException as exc:
        assert exc.status_code == 403
    else:
        raise AssertionError("jeton invalide accepté")


# ── Suppression d'un compte par l'admin : état en mémoire vidé ─────────────────

def test_suppression_de_compte_vide_les_taches_en_memoire(session):
    admin = _user(session, "admin", admin=True)
    cible = _user(session, "cible")
    cid = cible.id
    settings_mod._check_jobs[cid] = {"total": 3, "done": 1, "running": True}
    settings_mod._archive_running.add(cid)
    asyncio.run(admin_mod.delete_user(cid, admin=admin, session=session))
    assert cid not in settings_mod._check_jobs
    assert cid not in settings_mod._archive_running


# ── Purge démo : la config FreshRSS part avec le compte ────────────────────────

def test_purge_demo_supprime_la_config_freshrss(session):
    previous = settings.demo_mode
    settings.demo_mode = True
    try:
        user = demo.create_demo_space(session)
        uid = user.id
        session.add(FreshRSSConfig(user_id=uid, freshrss_url="https://f.exemple"))
        session.commit()
        demo.purge_expired_demo_users(session, ttl_hours=0)
    finally:
        settings.demo_mode = previous
    assert session.exec(select(FreshRSSConfig).where(FreshRSSConfig.user_id == uid)).all() == []


# ── Vérification des liens : un id réattribué n'est pas modifié ────────────────

def test_verification_ignore_un_lien_reattribue(engine, monkeypatch):
    with Session(engine) as s:
        a, b = _user(s, "a"), _user(s, "b")
        lien = Link(user_id=a.id, url="https://a.exemple/", title="a")
        s.add(lien)
        s.commit()
        lid, a_id, b_id = lien.id, a.id, b.id

    async def _check(url):
        # Pendant la vérification, le lien de A disparaît et B récupère son id.
        with Session(engine) as s:
            s.delete(s.get(Link, lid))
            s.commit()
            s.add(Link(id=lid, user_id=b_id, url="https://b.exemple/", title="b"))
            s.commit()
        return {"status": 404, "broken": True}

    monkeypatch.setattr(settings_mod, "db_engine", engine)
    monkeypatch.setattr(settings_mod, "_check_url", _check)
    asyncio.run(settings_mod._run_check_background(a_id))
    with Session(engine) as s:
        lk = s.get(Link, lid)
        assert lk.user_id == b_id and not lk.is_broken and lk.last_checked_at is None


# ── FreshRSS : pas d'URL d'article vers un hôte privé ──────────────────────────

def test_freshrss_refuse_une_url_d_article_privee():
    assert freshrss_mod._extract_url({"canonical": [{"href": "http://192.168.1.1/admin"}]}) is None
    assert freshrss_mod._extract_url({"alternate": [{"href": "https://exemple.fr/a"}]}) == "https://exemple.fr/a"


# ── DNS : une résolution lente est abandonnée ──────────────────────────────────

def test_resolution_dns_lente_abandonnee(monkeypatch):
    monkeypatch.setattr(net_guard, "_DNS_TIMEOUT", 0.2)
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a: time.sleep(1))

    async def _mesure():
        debut = time.monotonic()
        ok = await net_guard._hostname_resolves_public("lent.exemple")
        return ok, time.monotonic() - debut

    # Mesuré dans la boucle : asyncio.run attend ensuite la fin du thread.
    ok, duree = asyncio.run(_mesure())
    assert ok is False and duree < 0.9


# ── Configuration : ADMIN_EMAIL sans e-mail vérifié est signalé ────────────────

def test_admin_email_non_verifie_signale(caplog):
    with caplog.at_level(logging.WARNING, logger="excerpta"):
        Settings(admin_email="admin@exemple.fr", require_verified_email=False)
    assert "REQUIRE_VERIFIED_EMAIL=false" in caplog.text


# ── Fichiers statiques : nosniff ───────────────────────────────────────────────

def test_statique_avec_nosniff():
    from fastapi.testclient import TestClient

    from app.main import app
    r = TestClient(app).get("/static/app.js")
    assert r.status_code == 200
    assert r.headers.get("x-content-type-options") == "nosniff"
