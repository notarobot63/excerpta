"""Non-régression de la revue de code du 2026-12-25."""
import asyncio
import json
import re
import socket
import threading
from html.parser import HTMLParser

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.auth import get_current_user
from app.crypto import encrypt, hmac_key
from app.csrf import csrf_protect
from app.database import get_session
from app.main import app
from app.models import Folder, FreshRSSConfig, Link, LinkTagLink, Tag, User
from app.routes import api as api_mod
from app.routes import feed_import as fi
from app.routes import freshrss as fr
from app.routes import settings as st
from app.routes.links import archive, enrichment, net_guard, reader

API = {"X-API-Key": "cle"}


@pytest.fixture
def web(engine, monkeypatch):
    """Client connecté, avec les mêmes portées de session qu'en production."""
    with Session(engine) as s:
        s.add(User(oidc_sub="u", name="u", public_slug="u", api_key=encrypt("cle"), api_key_hmac=hmac_key("cle")))
        s.commit()

    def _session():
        with Session(engine) as s:
            yield s

    from fastapi import Depends

    def _user(session: Session = Depends(get_session, scope="function")):
        return session.exec(select(User)).first()

    async def _meta(url):
        return {}

    monkeypatch.setattr(enrichment, "_fetch_meta", _meta)
    for mod in (enrichment, archive, st):
        monkeypatch.setattr(mod, "db_engine", engine)
    app.dependency_overrides.update({
        get_session: _session, get_current_user: _user, csrf_protect: lambda: None})
    yield TestClient(app, follow_redirects=False)
    app.dependency_overrides.clear()


@pytest.fixture
def etoiles(engine, web, monkeypatch):
    """Dossier FreshRSS de trois liens importés ; rend (id du dossier, articles désétoilés)."""
    vus: list[str] = []

    async def _unstar(config, ids):
        assert config.freshrss_url  # lisible hors session
        vus.extend(ids)
        return 0

    monkeypatch.setattr(fr, "unstar_items", _unstar)
    with Session(engine) as s:
        f = Folder(user_id=1, name="FreshRSS")
        s.add(f)
        s.flush()
        s.add(FreshRSSConfig(user_id=1, freshrss_url="https://rss.example", folder_id=f.id, is_enabled=True))
        for i in (1, 2, 3):
            s.add(Link(user_id=1, url=f"https://a.example/{i}", title=str(i), folder_id=f.id, freshrss_item_id=f"tag:{i}"))
        s.commit()
        return f.id, vus


# ── Édition ──────────────────────────────────────────────────────────────────

def test_champs_absents_du_formulaire_laisses_intacts(web, engine, etoiles):
    """Étiquettes et dossiers masqués dans les réglages : le formulaire ne les
    envoie pas, l'édition ne doit ni les effacer ni désétoiler l'article."""
    fid, vus = etoiles
    with Session(engine) as s:
        s.add(Tag(id=7, user_id=1, name="python"))
        s.flush()
        s.add(LinkTagLink(link_id=1, tag_id=7))
        u = s.get(User, 1)
        u.tags_enabled = u.folders_enabled = False
        s.add(u)
        s.commit()
    page = web.get("/links/1/edit").text
    assert 'name="tags"' not in page and 'name="folder_id"' not in page
    web.post("/links/1/edit", data={"url": "https://a.example/1", "title": "Nouveau"})
    with Session(engine) as s:
        lk = s.get(Link, 1)
        assert (lk.title, lk.folder_id, [t.name for t in lk.tags]) == ("Nouveau", fid, ["python"])
    assert vus == []
    assert web.get("/api/v1/links?q=python", headers=API).json()["total"] == 1


def test_champs_vides_du_formulaire_vident(web, engine, etoiles):
    _, vus = etoiles
    with Session(engine) as s:
        s.add(Tag(id=7, user_id=1, name="python"))
        s.flush()
        s.add(LinkTagLink(link_id=1, tag_id=7))
        s.commit()
    web.post("/links/1/edit", data={"url": "https://a.example/1", "title": "x", "tags": "", "folder_id": ""})
    with Session(engine) as s:
        lk = s.get(Link, 1)
        assert lk.folder_id is None and lk.tags == []
    assert vus == ["tag:1"]


def _lien_complet(engine):
    with Session(engine) as s:
        s.add(Link(user_id=1, url="https://a.example/", title="A", reader_html="<p>vieux</p>", reader_title="A",
                   archived_url="https://web.archive.org/a", archive_status="ok", is_broken=True, check_status=404))
        s.commit()


def test_changer_l_url_oublie_ce_qui_decrivait_l_ancienne_page(web, engine):
    _lien_complet(engine)
    web.post("/links/1/edit", data={"url": "https://b.example/", "title": "B"})
    with Session(engine) as s:
        lk = s.get(Link, 1)
        assert [lk.reader_html, lk.reader_title, lk.archived_url, lk.archive_status, lk.is_broken, lk.check_status] == [None] * 6


def test_editer_sans_changer_l_url_garde_tout(web, engine):
    _lien_complet(engine)
    web.post("/links/1/edit", data={"url": "https://a.example/", "title": "B"})
    with Session(engine) as s:
        lk = s.get(Link, 1)
        assert lk.reader_html and lk.archived_url and lk.is_broken


def test_extraction_lecteur_ignoree_si_l_url_a_change(session, engine, monkeypatch):
    session.add(User(oidc_sub="u"))
    session.commit()
    session.add(Link(user_id=1, url="https://a.example/"))
    session.commit()

    async def _extract(url):
        with Session(engine) as s:
            lk = s.get(Link, 1)
            lk.url = "https://b.example/"
            s.add(lk)
            s.commit()
        return {"title": "A", "html": "<p>A</p>"}

    monkeypatch.setattr(reader, "_extract_reader", _extract)
    lk = asyncio.run(reader.extract_and_store_reader(session, session.get(Link, 1)))
    assert lk.reader_html is None


class _Forms(HTMLParser):
    """Relève les formulaires imbriqués et les attributs `form=` des boutons."""
    def __init__(self):
        super().__init__()
        self.depth, self.nested, self.ids, self.refs = 0, 0, {}, set()

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form":
            self.nested += self.depth > 0
            self.depth += 1
            self.ids[a.get("id")] = a.get("action")
        elif a.get("form"):
            self.refs.add(a["form"])

    def handle_endtag(self, tag):
        self.depth -= tag == "form"


def test_page_d_edition_sans_formulaire_imbrique(web, etoiles):
    p = _Forms()
    p.feed(web.get("/links/1/edit").text)
    assert p.nested == 0, "le navigateur ignore un formulaire imbriqué"
    assert p.refs == {"archive-form", "delete-form"}
    assert p.ids["archive-form"] == "/links/1/archive" and p.ids["delete-form"] == "/links/1/delete"


# ── Suppressions : l'article FreshRSS perd son étoile ────────────────────────

@pytest.mark.parametrize("action, attendu", [
    (lambda c, f: c.post("/links/bulk-delete", data={"link_ids": ["1", "2"]}), ["tag:1", "tag:2"]),
    (lambda c, f: c.delete("/api/v1/links/1", headers=API), ["tag:1"]),
    (lambda c, f: c.post(f"/folders/{f}/delete", data={"delete_links": "1"}), ["tag:1", "tag:2", "tag:3"]),
    (lambda c, f: c.post("/links/1/delete", data={"unstar_freshrss": "1"}), ["tag:1"]),
    (lambda c, f: c.post("/links/1/delete", data={}), []),
    (lambda c, f: c.post(f"/folders/{f}/delete", data={"delete_links": "0"}), []),
])
def test_suppression_desetoile_les_articles(web, etoiles, action, attendu):
    """Sans désétoilage, le lien supprimé revenait à la synchro suivante."""
    fid, vus = etoiles
    assert action(web, fid).status_code < 400
    assert vus == attendu


def test_page_liens_casses_desetoile_et_confirme(web, engine, etoiles):
    with Session(engine) as s:
        lk = s.get(Link, 1)
        lk.is_broken = True
        s.add(lk)
        s.commit()
    page = web.get("/settings/check-links").text
    assert 'name="unstar_freshrss" value="1"' in page
    for fonction in ("deleteAll", "submitBulkCheckLinks"):
        corps = re.search(rf"function {fonction}\(\) \{{(.*?)\n\}}", page, re.S).group(1)
        assert "confirmDelete(" in corps


# ── Synchro FreshRSS ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("reponses", [[500], [200, 502]])
def test_liste_des_etoiles_en_erreur_n_est_pas_une_liste_vide(monkeypatch, reponses):
    codes = iter(reponses)

    async def _req(*a, **k):
        corps = {"items": [{"id": str(i)} for i in range(200)], "continuation": "c"}
        return httpx.Response(next(codes), content=json.dumps(corps))

    monkeypatch.setattr(fr, "safe_request", _req)
    with pytest.raises(RuntimeError, match="HTTP"):
        asyncio.run(fr._greader_starred("https://rss.example", "x"))


@pytest.mark.parametrize("date", [10**20, "demain", [1]])
def test_date_aberrante_ne_bloque_pas_la_synchro(engine, etoiles, monkeypatch, date):
    async def _rien(*a):
        return None

    async def _starred(*a):
        return [{"id": "tag:9", "canonical": [{"href": "https://z.example/"}], "published": date}]

    for nom in ("_assert_safe_freshrss_url", "_greader_auth", "refresh_links_meta"):
        monkeypatch.setattr(fr, nom, _rien)
    monkeypatch.setattr(fr, "_greader_starred", _starred)

    async def _go():
        with Session(engine) as s:
            return await fr.sync_user(s.exec(select(FreshRSSConfig)).one(), s)
    assert asyncio.run(_go()) == 1


# ── Vérificateur de liens ────────────────────────────────────────────────────

def _dns(monkeypatch, errno):
    async def _fail(host):
        raise socket.gaierror(errno, "dns")
    monkeypatch.setattr(net_guard, "_getaddrinfo", _fail)
    monkeypatch.setattr(net_guard, "_DNS_RETRY_DELAY", 0)
    net_guard._dns_cache.clear()


def test_panne_dns_n_est_pas_un_lien_casse(monkeypatch):
    _dns(monkeypatch, socket.EAI_AGAIN)
    assert asyncio.run(st._check_url("https://exemple.org/"))["broken"] is None


def test_panne_dns_apres_mise_en_cache_du_nom(monkeypatch):
    _dns(monkeypatch, socket.EAI_AGAIN)

    async def _refus(*a):
        raise httpx.ConnectError("Temporary failure in name resolution")
    monkeypatch.setattr(st, "_check_status", _refus)
    assert asyncio.run(st._check_url("https://exemple.org/"))["broken"] is None


def test_domaine_disparu_reste_casse(monkeypatch):
    _dns(monkeypatch, socket.EAI_NONAME)
    assert asyncio.run(st._check_url("https://exemple.org/"))["broken"] is True


@pytest.mark.parametrize("url", ["https://93.184.215.14:8443/", "http://192.168.1.10/"])
def test_url_jamais_contactee_n_est_pas_cassee(url):
    assert asyncio.run(st._check_url(url))["broken"] is None


def test_liens_non_verifiables_annonces(web, engine):
    from app.models import _utcnow
    with Session(engine) as s:
        s.add(Link(user_id=1, url="https://a.example:8443/", last_checked_at=_utcnow()))
        s.commit()
    page = web.get("/settings/check-links", headers={"accept-language": "en"}).text
    assert "1 could not be checked" in page and "all valid" not in page


# ── Connexions et boucle d'événements ────────────────────────────────────────

def test_aucune_connexion_retenue_pendant_les_taches_de_fond(web, engine, monkeypatch):
    """Quinze ajouts simultanés épuisaient le pool et gelaient l'application."""
    vus = []

    async def _meta(url):
        vus.append(engine.pool.checkedout())
        return {}

    class _Client:
        async def post(self, *a, **k):
            vus.append(engine.pool.checkedout())
            return httpx.Response(200)

    async def _many(user_id, ids):
        vus.append(engine.pool.checkedout())

    monkeypatch.setattr(enrichment, "_fetch_meta", _meta)
    monkeypatch.setattr(api_mod, "_fetch_meta", _meta)
    monkeypatch.setattr(net_guard, "_http_client", _Client())
    monkeypatch.setattr(st, "_archive_many", _many)
    web.post("/links/add", data={"url": "https://a.example/"})
    web.post("/api/v1/links", json={"url": "https://b.example/"}, headers=API)
    web.post("/links/1/archive")
    web.post("/links/1/edit", data={"url": "https://c.example/", "title": "c"})
    web.post("/settings/archive-all")
    web.get("/api/v1/fetch-meta?url=https://a.example/", headers=API)
    assert vus == [0] * 8


def test_toutes_les_routes_rendent_leur_session_avant_les_taches_de_fond():
    """Une seule route à la portée par défaut suffirait à retenir une connexion."""
    from pathlib import Path
    racine = Path(api_mod.__file__).parents[1]
    oublis = [p.name for p in racine.rglob("*.py")
              if re.search(r"= Depends\(get_session\)", p.read_text())]
    assert oublis == []


def test_analyse_du_flux_hors_de_la_boucle(monkeypatch):
    vus = []

    async def _req(*a, **k):
        return httpx.Response(200, content=b"<rss/>")

    monkeypatch.setattr(fi, "safe_request", _req)
    monkeypatch.setattr(fi, "parse_feed", lambda body, known: vus.append(threading.current_thread()) or [])
    asyncio.run(fi._fetch_feed("https://f.example/"))
    assert vus and vus[0] is not threading.main_thread()


def test_description_extraite_pour_les_seules_nouvelles_entrees(monkeypatch):
    lus = []
    monkeypatch.setattr(fi, "_html_text", lambda raw: lus.append(raw) or raw)
    flux = b"".join(b"<item><link>https://a.example/%d</link><description>d%d</description></item>" % (i, i)
                    for i in range(3))
    fi.parse_feed(b"<rss>" + flux + b"</rss>", frozenset({"https://a.example/0", "https://a.example/1"}))
    assert lus == ["d2"]


def test_import_hors_de_la_boucle_et_par_lots(web, engine, monkeypatch):
    fil = []
    vrai = st.parse_bookmarks
    monkeypatch.setattr(st, "parse_bookmarks", lambda h: fil.append(threading.current_thread().name) or vrai(h))
    monkeypatch.setattr(st, "_IMPORT_BATCH", 2)
    html = "<!DOCTYPE NETSCAPE-Bookmark-file-1><DL><p><DT><H3>D</H3><DL><p>" + "".join(
        f'<DT><A HREF="https://a.example/{i}" TAGS="commun,t{i}">t{i}</A>' for i in (0, 1, 2, 3, 4, 0)) + "</DL></DL>"
    fichier = {"file": ("b.html", html)}
    r = web.post("/settings/import", files=fichier)
    assert r.headers["location"] == "/settings/import?imported=5&skipped=1"
    assert fil[0].startswith("asyncio_"), "l'import doit tourner dans un thread de travail"
    with Session(engine) as s:
        assert len(s.exec(select(Folder)).all()) == 1
        assert len(s.exec(select(Tag)).all()) == 6
    assert web.get("/api/v1/links?q=commun", headers=API).json()["total"] == 5
    assert web.post("/settings/import", files=fichier).headers["location"].endswith("imported=0&skipped=6")
