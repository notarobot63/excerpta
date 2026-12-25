"""Non-régression des constats mineurs (15, 17 à 25, 27) de la revue du 2026-12-25."""
import asyncio
import socket
from types import SimpleNamespace
from xml.dom import minidom

import httpcore
import pytest
from sqlmodel import Session, select

from app import database, main
from app.models import Folder, FreshRSSConfig, Link, Tag
from app.netscape import build_bookmarks, parse_bookmarks
from app.routes import freshrss as fr
from app.routes.links import net_guard

from tests.test_revue_2026_12_25 import API, etoiles, web  # noqa: F401 - fixtures

GEANT = 10**30


def _tags(link_tags):
    return parse_bookmarks(f'<DL><p><DT><A HREF="https://a.example" TAGS="{link_tags}">A</A></DL>')[0]["tags"]


def test_etiquette_a_plusieurs_mots_survit_a_export_import():
    from datetime import datetime
    for noms in (["machine learning"], ["machine learning", "ia"]):
        lien = SimpleNamespace(url="https://a.example", title="A", note="", description="", folder_id=None,
                               created_at=datetime(2026, 1, 1), tags=[SimpleNamespace(name=n) for n in noms])
        assert parse_bookmarks(build_bookmarks([lien], []))[0]["tags"] == noms


def test_etiquettes_des_autres_outils():
    assert _tags("Machine Learning, ia") == ["machine learning", "ia"]
    assert _tags("python web") == ["python", "web"]


@pytest.mark.parametrize("etoiles_recues", [[], [{"id": "x"}]])
def test_synchro_sans_article_met_la_date_a_jour(engine, web, monkeypatch, etoiles_recues):
    async def _ok(*a):
        return None

    async def _items(*a):
        return etoiles_recues

    monkeypatch.setattr(fr, "_assert_safe_freshrss_url", _ok)
    monkeypatch.setattr(fr, "_greader_auth", _ok)
    monkeypatch.setattr(fr, "_greader_starred", _items)
    monkeypatch.setattr(fr, "decrypt", lambda v: v)
    with Session(engine) as s:
        s.add(FreshRSSConfig(user_id=1, freshrss_url="https://rss.example", is_enabled=True))
        s.commit()
        assert asyncio.run(fr.sync_user(s.get(FreshRSSConfig, 1), s)) == 0
    with Session(engine) as s:
        assert s.get(FreshRSSConfig, 1).last_sync is not None
        assert s.exec(select(Folder)).all() == [], "pas de dossier vide recréé"


@pytest.mark.parametrize("ident", ["²", str(GEANT), str(2**63), "9" * 5000])
def test_identifiants_invalides_ignores(web, etoiles, ident):
    fid, _ = etoiles
    assert web.post("/links/bulk-delete", data={"link_ids": ident}).status_code == 303
    assert web.post("/links/bulk-move", json={"link_ids": [ident], "folder_id": fid}).status_code == 200
    assert web.post("/links/bulk-tag", json={"link_ids": [ident], "tags": "a"}).status_code == 200
    assert web.post("/folders/add", data={"name": "d", "parent_id": ident}).status_code == 303
    assert web.post("/links/1/move", json={"folder_id": ident}).status_code == 404


def test_entiers_hors_plage_refuses(web, etoiles):
    assert web.get(f"/?group_id={GEANT}").status_code == 422
    assert web.get(f"/links/{GEANT}/edit").status_code == 422
    assert web.get(f"/api/v1/links?group_id={GEANT}", headers=API).status_code == 422
    r = web.post("/api/v1/links", headers=API, json={"url": "https://z.example", "folder_id": GEANT})
    assert r.status_code == 422


@pytest.mark.parametrize("chemin", ["/links/1/move", "/links/bulk-move", "/links/bulk-tag"])
@pytest.mark.parametrize("corps", ["[]", '"x"', "3", "null", "{pas du json"])
def test_corps_json_invalide(web, etoiles, chemin, corps):
    r = web.post(chemin, content=corps, headers={"Content-Type": "application/json"})
    assert r.status_code == 422


def test_dossier_disparu(web, engine, etoiles):
    fid, vus = etoiles
    assert web.post("/links/1/move", json={"folder_id": 999}).status_code == 404
    assert web.post("/links/bulk-move", json={"link_ids": ["1", 2], "folder_id": 999}).status_code == 404
    web.post("/links/3/edit", data={"url": "https://a.example/3", "title": "t", "folder_id": "999"})
    with Session(engine) as s:
        assert [s.get(Link, i).folder_id for i in (1, 2, 3)] == [fid] * 3
    assert vus == []
    # Un dossier vide reste un déplacement voulu vers la racine.
    assert web.post("/links/bulk-move", json={"link_ids": ["1", 2], "folder_id": None}).status_code == 200
    with Session(engine) as s:
        assert [s.get(Link, i).folder_id for i in (1, 2)] == [None, None]
    assert sorted(vus) == ["tag:1", "tag:2"]


def test_flux_public_sans_caractere_interdit(web, engine):
    with Session(engine) as s:
        s.add(Link(user_id=1, url="https://a.example", title="a\x0bb\uffff é 😀", description="\x00\x1b<x>", is_public=True))
        s.commit()
    r = web.get("/u/u/feed.xml")
    doc = minidom.parseString(r.content)
    assert doc.getElementsByTagName("item")[0].getElementsByTagName("title")[0].firstChild.data == "ab é 😀"


def _connexion(monkeypatch, adresses, joignables, timeout=8.0):
    essais = []

    async def _resout(host):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, 0)) for a in adresses]

    class _Interne:
        async def connect_tcp(self, ip, port, timeout=None, **kw):
            essais.append((ip, timeout))
            if ip in joignables:
                return ip
            raise httpcore.ConnectTimeout("x") if len(essais) % 2 else httpcore.ConnectError("x")

    monkeypatch.setattr(net_guard, "_getaddrinfo", _resout)
    backend = net_guard._PinnedBackend()
    backend._inner = _Interne()
    try:
        return asyncio.run(backend.connect_tcp("a.example", 443, timeout=timeout)), essais
    except httpcore.ConnectError as exc:
        return exc, essais
    except httpcore.ConnectTimeout as exc:
        return exc, essais


def test_toutes_les_adresses_sont_essayees(monkeypatch):
    ips = ["1.1.1.1", "1.1.1.1", "8.8.8.8", "9.9.9.9"]
    issue, essais = _connexion(monkeypatch, ips, {"9.9.9.9"})
    assert issue == "9.9.9.9"
    assert [ip for ip, _ in essais] == ["1.1.1.1", "8.8.8.8", "9.9.9.9"]
    assert essais[0][1] == pytest.approx(8 / 3, abs=0.1)
    issue, essais = _connexion(monkeypatch, ips, set(), timeout=None)
    assert isinstance(issue, Exception) and len(essais) == 3


def test_une_adresse_privee_dans_le_lot_bloque_tout(monkeypatch):
    issue, essais = _connexion(monkeypatch, ["1.1.1.1", "192.168.0.1"], {"1.1.1.1"})
    assert isinstance(issue, httpcore.ConnectError) and essais == []


def test_virgule_dans_une_etiquette(web, engine):
    with Session(engine) as s:
        s.add(Tag(id=7, user_id=1, name="python"))
        s.commit()
    assert web.post("/tags/7/rename", json={"name": "a,b"}).status_code == 422
    with Session(engine) as s:
        assert s.get(Tag, 7).name == "python"
    web.post("/api/v1/links", headers=API, json={"url": "https://z.example", "tags": ["c, d", "e"]})
    assert web.get("/api/v1/links", headers=API).json()["links"][0]["tags"] == ["c", "d", "e"]


def test_archivage_interrompu_passe_en_echec(engine, web, monkeypatch):
    monkeypatch.setattr(database, "engine", engine)
    with Session(engine) as s:
        for i, etat in enumerate(["pending", "ok", None], 1):
            s.add(Link(user_id=1, url=f"https://a.example/{i}", title="t", archive_status=etat))
        s.commit()
    database.fail_interrupted_archives()
    with Session(engine) as s:
        assert [s.get(Link, i).archive_status for i in (1, 2, 3)] == ["failed", "ok", None]


@pytest.mark.parametrize("intervalle", [0, -5])
def test_intervalle_nul_desactive_la_synchro(monkeypatch, intervalle):
    async def _interdit():
        raise AssertionError("synchro lancée")

    monkeypatch.setattr(main.settings, "freshrss_sync_interval", intervalle)
    monkeypatch.setattr(main, "sync_all_enabled", _interdit)
    asyncio.run(asyncio.wait_for(main._freshrss_loop(), 1))
