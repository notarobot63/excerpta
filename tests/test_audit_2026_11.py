"""Non-régression des constats de l'audit de sécurité du 2026-11-06 (2, 3, 5, 7).

Les constats 1 et 6 sont couverts dans test_admin_auth.py et test_features.py.
"""
import asyncio
import socket

import httpcore
import httpx
import pytest
from sqlmodel import Session

from app.models import FreshRSSConfig, User
from app.routes import freshrss as freshrss_mod
from app.routes.links import enrichment as enrichment_mod
from app.routes.links import net_guard


# ── Constat 2 : analyse hors boucle, sur un préfixe borné ──────────────────────

def test_fetch_meta_analyse_dans_un_thread_sur_un_prefixe(monkeypatch):
    seen = {}

    def _spy(html, final_url):
        import threading
        seen["thread"] = threading.current_thread() is not threading.main_thread()
        seen["len"] = len(html)
        return {"title": "t"}

    body = b"<html><head><title>t</title></head><body>" + b"<p>x</p>" * 200_000
    monkeypatch.setattr(enrichment_mod, "_parse_meta", _spy)
    monkeypatch.setattr(enrichment_mod, "_assert_public_url", lambda u: asyncio.sleep(0, True))
    monkeypatch.setattr(net_guard, "_http_client",
                        httpx.AsyncClient(transport=httpx.MockTransport(
                            lambda r: httpx.Response(200, content=body, headers={"content-type": "text/html"}))))
    assert asyncio.run(enrichment_mod._fetch_meta("https://exemple.test/")) == {"title": "t"}
    assert seen["thread"] is True
    assert seen["len"] <= enrichment_mod._META_PARSE_BYTES < len(body)


# ── Constat 3 : délai total sur la lecture d'un corps ──────────────────────────

class _Drip:
    headers: dict = {}
    is_stream_consumed = False

    async def aiter_raw(self):
        while True:
            await asyncio.sleep(0.05)
            yield b"x"


def test_read_limited_coupe_un_corps_distille():
    with pytest.raises(net_guard._TooLarge):
        asyncio.run(asyncio.wait_for(net_guard._read_limited(_Drip(), 10_000, deadline=0.3), 5))


# ── Constat 5 : pas de synchro FreshRSS pour un compte désactivé ───────────────

def test_sync_all_enabled_ignore_les_comptes_inactifs(engine, monkeypatch):
    with Session(engine) as s:
        actif = User(oidc_sub="actif", is_active=True)
        inactif = User(oidc_sub="inactif", is_active=False)
        s.add(actif)
        s.add(inactif)
        s.commit()
        for u in (actif, inactif):
            s.add(FreshRSSConfig(user_id=u.id, freshrss_url="https://rss.exemple.test", is_enabled=True))
        s.commit()
        actif_id = actif.id

    synced = []

    async def _sync(cfg, session):
        synced.append(cfg.user_id)
        return 0

    monkeypatch.setattr(freshrss_mod, "engine", engine)
    monkeypatch.setattr(freshrss_mod, "sync_user", _sync)
    asyncio.run(freshrss_mod.sync_all_enabled())
    assert synced == [actif_id]


# ── Constat 7 : IP validée et épinglée à la connexion ──────────────────────────

def _fake_resolution(monkeypatch, ip):
    async def _gai(host):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 0))]
    monkeypatch.setattr(net_guard, "_getaddrinfo", _gai)


def test_backend_refuse_une_resolution_privee_avant_connexion(monkeypatch):
    _fake_resolution(monkeypatch, "127.0.0.1")
    backend = net_guard._PinnedBackend()

    async def _never(*a, **k):
        raise AssertionError("aucune connexion ne doit partir")
    monkeypatch.setattr(backend._inner, "connect_tcp", _never)
    with pytest.raises(httpcore.ConnectError):
        asyncio.run(backend.connect_tcp("rebind.test", 80))


def test_backend_se_connecte_a_l_ip_validee(monkeypatch):
    _fake_resolution(monkeypatch, "93.184.216.34")
    backend = net_guard._PinnedBackend()
    called = {}

    async def _connect(host, port, **k):
        called["host"] = host
        return "stream"
    monkeypatch.setattr(backend._inner, "connect_tcp", _connect)
    assert asyncio.run(backend.connect_tcp("exemple.test", 443)) == "stream"
    assert called["host"] == "93.184.216.34"


def test_guarded_transport_branche_le_backend():
    # Casse si httpx/httpcore renomment l'attribut privé utilisé.
    transport = net_guard.guarded_transport()
    assert isinstance(transport._pool._network_backend, net_guard._PinnedBackend)
