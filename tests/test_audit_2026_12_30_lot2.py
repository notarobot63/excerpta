"""Non-régression de l'audit de sécurité du 2026-12-30, lot 2 : synchronisations
FreshRSS et flux (E), secrets et droits (F)."""
import asyncio
import json
import time

import httpx
import pytest
from sqlmodel import Session, select

from app.crypto import decrypt, encrypt, hmac_key
from app.models import FeedImportConfig, FreshRSSConfig, Link, User
from app.routes import feed_import as fi
from app.routes import freshrss as fr
from app.routes import settings as settings_mod
from app.routes.links import net_guard, reader


@pytest.fixture
def user(session):
    u = User(oidc_sub="s", api_key=encrypt("ancienne"), api_key_hmac=hmac_key("ancienne"))
    session.add(u)
    session.commit()
    session.refresh(u)
    return u


@pytest.fixture
def config(session, user):
    c = FreshRSSConfig(user_id=user.id, freshrss_url="https://rss.example", freshrss_user="u",
                       freshrss_token=encrypt("motdepasse"), is_enabled=True)
    session.add(c)
    session.commit()
    return c


@pytest.fixture
def feed(session, user):
    c = FeedImportConfig(user_id=user.id, feed_url=encrypt("https://f.example/rss"), is_enabled=True)
    session.add(c)
    session.commit()
    return c


async def _rien(*a, **k):
    return None


def _article(n, contenu="", **plus):
    return {"id": f"i{n}", "title": f"T{n}", "canonical": [{"href": f"https://a.example/{n}"}],
            "summary": {"content": contenu}, **plus}


def _serveur(monkeypatch, articles, pendant=lambda: None):
    """Serveur FreshRSS factice ; `pendant` est appelé à chaque attente réseau."""
    async def _attente(*a, **k):
        pendant()
        await asyncio.sleep(0)
        return "x"

    async def _etoiles(*a):
        pendant()
        await asyncio.sleep(0)
        return [fr._compact(a) for a in articles]

    monkeypatch.setattr(fr, "_assert_safe_freshrss_url", _attente)
    monkeypatch.setattr(fr, "_greader_auth", _attente)
    monkeypatch.setattr(fr, "_greader_starred", _etoiles)
    monkeypatch.setattr(fr, "refresh_links_meta", _rien)


# ── E : connexions rendues pendant les attentes ────────────────────────────────

def test_la_synchro_freshrss_ne_garde_pas_de_connexion(monkeypatch, engine, session, config):
    prises = []
    _serveur(monkeypatch, [_article(1, "<p>x</p>")], lambda: prises.append(engine.pool.checkedout()))
    assert asyncio.run(fr.sync_user(config, session)) == 1
    assert prises == [0, 0, 0]


def test_le_desetoilage_de_rattrapage_ne_garde_pas_de_connexion(monkeypatch, engine, session, user, config):
    session.add(Link(user_id=user.id, url="https://a.example/1", title="t", freshrss_item_id="i1"))
    session.commit()
    vus = []

    async def _unstar(cfg, ids):
        vus.append((engine.pool.checkedout(), cfg.freshrss_url, ids))

    _serveur(monkeypatch, [_article(1)])
    monkeypatch.setattr(fr, "unstar_items", _unstar)
    asyncio.run(fr.sync_user(config, session))
    assert vus == [(0, "https://rss.example", ["i1"])]


def test_la_synchro_d_un_flux_ne_garde_pas_de_connexion(monkeypatch, engine, session, feed):
    prises = []

    async def _fetch(url, known):
        prises.append(engine.pool.checkedout())
        return []

    monkeypatch.setattr(fi, "_fetch_feed", _fetch)
    asyncio.run(fi.sync_feed(feed, session))
    assert prises == [0]


@pytest.mark.parametrize("module, nom", [(fr, "freshrss"), (fi, "feed")])
def test_attendre_son_tour_ne_garde_pas_de_connexion(monkeypatch, engine, session, config, feed, module, nom):
    async def _run():
        verrou = module._sync_locks[config.user_id] = asyncio.Lock()
        await verrou.acquire()
        synchro = fr.sync_user(config, session) if module is fr else fi.sync_feed(feed, session)
        tache = asyncio.create_task(synchro)
        await asyncio.sleep(0.05)
        prises = engine.pool.checkedout()
        tache.cancel()
        await asyncio.gather(tache, return_exceptions=True)
        return prises

    try:
        assert asyncio.run(_run()) == 0
    finally:
        module._sync_locks.clear()


def test_enregistrer_les_reglages_ne_garde_pas_de_connexion(monkeypatch, engine, session, user, feed):
    prises = []

    async def _public(url):
        prises.append(engine.pool.checkedout())
        return True

    monkeypatch.setattr(fr, "_assert_public_url", _public)
    monkeypatch.setattr(fi, "_assert_public_url", _public)
    asyncio.run(fr.freshrss_settings_save(request=None, freshrss_url="https://rss.example", freshrss_user="u",
                                          freshrss_token="t", group_name="F", is_enabled="on",
                                          current_user=user, session=session))
    asyncio.run(fi.feed_import_add(feed_url="https://g.example/", group_name="G", interval_minutes=30,
                                   current_user=user, session=session))
    asyncio.run(fi.feed_import_save(feed_id=feed.id, feed_url="https://h.example/", group_name="G",
                                    interval_minutes=30, is_enabled="on", current_user=user, session=session))
    assert prises == [0, 0, 0]


def test_rien_n_est_ecrit_si_la_configuration_change_pendant_la_synchro(monkeypatch, engine, session, config, feed):
    def _changer(modele, **valeurs):
        with Session(engine) as autre:
            ligne = autre.exec(select(modele)).one()
            for k, v in valeurs.items():
                setattr(ligne, k, v)
            autre.add(ligne)
            autre.commit()

    _serveur(monkeypatch, [_article(1)], lambda: _changer(FreshRSSConfig, freshrss_url="https://autre.example"))
    with pytest.raises(RuntimeError, match="changed"):
        asyncio.run(fr.sync_user(config, session))

    async def _fetch(url, known):
        _changer(FeedImportConfig, feed_url=encrypt("https://autre.example/"))
        return [{"url": "https://a.example/9", "title": "t", "description": "", "published": None}]

    monkeypatch.setattr(fi, "_fetch_feed", _fetch)
    with pytest.raises(fi.FeedChanged):
        asyncio.run(fi._sync_recording_error(feed, session))
    session.rollback()
    assert session.exec(select(Link)).all() == []


def test_un_flux_supprime_pendant_sa_synchro_ne_casse_rien(monkeypatch, engine, session, feed):
    async def _fetch(url, known):
        with Session(engine) as autre:
            autre.delete(autre.exec(select(FeedImportConfig)).one())
            autre.commit()
        return []

    monkeypatch.setattr(fi, "_fetch_feed", _fetch)
    with pytest.raises(fi.FeedChanged):
        asyncio.run(fi._sync_recording_error(feed, session))


def test_un_flux_lent_est_abandonne(monkeypatch, session, feed):
    async def _fetch(url, known):
        await asyncio.sleep(30)

    monkeypatch.setattr(fi, "_fetch_feed", _fetch)
    monkeypatch.setattr(fi, "_SYNC_DEADLINE", 0.05)
    with pytest.raises(TimeoutError):
        asyncio.run(fi._sync_recording_error(feed, session))
    session.refresh(feed)
    assert feed.last_error and feed.last_sync


# ── E : contenus plafonnés ─────────────────────────────────────────────────────

def test_les_articles_freshrss_sont_reduits_et_bornes(monkeypatch):
    monkeypatch.setattr(fr, "_MAX_TOTAL_HTML", 3 * fr._MAX_ITEM_HTML)
    articles = [_article(n, "x" * 200_000, inutile=[[]] * 1000) for n in range(6)]
    articles.append(_article(7, canonical_x=1) | {"canonical": [{"href": "https://a.example/" + "x" * 5000}]})
    corps = json.dumps({"items": articles}).encode()

    async def _requete(*a, **k):
        return httpx.Response(200, content=corps)

    monkeypatch.setattr(fr, "safe_request", _requete)
    items = asyncio.run(fr._greader_starred("https://rss.example", "x"))
    assert all("inutile" not in i for i in items)
    assert sum(len(i["summary"]["content"]) for i in items) <= 3 * fr._MAX_ITEM_HTML
    assert [fr._extract_url(i) for i in items] == [f"https://a.example/{n}" for n in range(6)] + [None]


def test_la_synchro_garde_description_vignette_et_date(monkeypatch, session, config):
    _serveur(monkeypatch, [_article(1, '<p>Un <b>résumé</b></p><img src="https://a.example/i.png">', published=1700000000)])
    asyncio.run(fr.sync_user(config, session))
    lien = session.exec(select(Link)).one()
    assert (lien.title, lien.description, lien.thumbnail_url) == ("T1", "Un résumé", "https://a.example/i.png")
    assert (lien.created_at.year, lien.freshrss_item_id) == (2023, "i1")


def _rss(contenu):
    return f"<rss><channel>{contenu}</channel></rss>".encode()


def test_les_items_imbriques_ne_recopient_pas_le_texte():
    n = 60
    corps = _rss("<item><link>https://a.example/</link><title>" * n + "x" * 100_000 + "</title></item>" * n)
    entrees = fi.parse_feed(corps)
    assert len(entrees) == 1 and len(entrees[0]["title"]) <= fi.MAX_TITLE_LEN


def test_une_description_geante_ne_coute_presque_rien():
    corps = _rss("<item><link>https://a.example/</link><description><![CDATA[" + "<a>" * 3_000_000 + "]]></description></item>")
    debut = time.perf_counter()
    assert len(fi.parse_feed(corps)) == 1
    assert time.perf_counter() - debut < 5


def test_les_adresses_demesurees_sont_ignorees():
    longue = "https://a.example/" + "x" * 5000
    corps = _rss(f"<item><link>{longue}</link></item><item><link>https://a.example/ok</link></item>")
    assert [e["url"] for e in fi.parse_feed(corps)] == ["https://a.example/ok"]


def test_l_historique_d_un_flux_est_borne_en_taille():
    urls = [f"https://a.example/{n}/" + "x" * 1900 for n in range(2000)]
    garde = fi._bounded_seen(urls).split("\n")
    assert len("\n".join(garde)) <= fi._MAX_SEEN_CHARS
    assert garde == urls[:len(garde)] and len(garde) > 400


# ── F : cookies sortants ───────────────────────────────────────────────────────

def _client(monkeypatch, handler):
    async def _public(url):
        return True

    monkeypatch.setattr(net_guard, "_assert_public_url", _public)
    monkeypatch.setattr(net_guard, "_http_client", httpx.AsyncClient(
        transport=httpx.MockTransport(handler), cookies=net_guard.no_cookies()))


def test_aucun_cookie_ne_passe_d_une_requete_a_l_autre(monkeypatch):
    recus = []

    def _handler(req):
        recus.append(req.headers.get("cookie"))
        return httpx.Response(200, headers={"set-cookie": "session=victime; Path=/"})

    _client(monkeypatch, _handler)

    async def _run():
        for _ in range(2):
            await net_guard.safe_request("GET", "https://site.example/")

    asyncio.run(_run())
    assert recus == [None, None]


def test_un_cookie_sert_le_temps_d_une_redirection_et_reste_sur_son_site(monkeypatch):
    recus = []

    def _handler(req):
        recus.append((req.url.host, req.headers.get("cookie"), req.headers.get("x-test")))
        if len(recus) < 3:
            cible = "https://site.example/" if len(recus) == 1 else "https://autre.example/"
            return httpx.Response(302, headers={"set-cookie": "vu=1; Path=/", "location": cible})
        return httpx.Response(200)

    _client(monkeypatch, _handler)
    asyncio.run(net_guard.safe_request("GET", "https://site.example/", headers={"X-Test": "a"}))
    assert recus == [("site.example", None, "a"), ("site.example", "vu=1", "a"), ("autre.example", None, "a")]


def test_l_application_utilise_bien_un_client_sans_cookies():
    from pathlib import Path
    assert "cookies=no_cookies()" in Path("app/main.py").read_text()


# ── F : mot de passe FreshRSS ──────────────────────────────────────────────────

def _enregistrer(monkeypatch, session, user, url, token=""):
    async def _public(u):
        return True

    monkeypatch.setattr(fr, "_assert_public_url", _public)
    return asyncio.run(fr.freshrss_settings_save(
        request=None, freshrss_url=url, freshrss_user="u", freshrss_token=token, group_name="FreshRSS",
        is_enabled="on", current_user=user, session=session))


@pytest.mark.parametrize("url", ["https://pirate.example", "http://rss.example", "https://rss.example:8443"])
def test_changer_de_serveur_exige_de_ressaisir_le_mot_de_passe(monkeypatch, session, user, config, url):
    reponse = _enregistrer(monkeypatch, session, user, url)
    assert "token_needed" in reponse.headers["location"]
    session.refresh(config)
    assert config.freshrss_url == "https://rss.example"


def test_changer_de_serveur_avec_un_nouveau_mot_de_passe(monkeypatch, session, user, config):
    _enregistrer(monkeypatch, session, user, "https://nouveau.example", "neuf")
    session.refresh(config)
    assert (config.freshrss_url, decrypt(config.freshrss_token)) == ("https://nouveau.example", "neuf")


@pytest.mark.parametrize("url", ["https://rss.example/", "https://RSS.example:443/chemin"])
def test_le_meme_serveur_garde_son_mot_de_passe(monkeypatch, session, user, config, url):
    assert "saved" in _enregistrer(monkeypatch, session, user, url).headers["location"]
    session.refresh(config)
    assert decrypt(config.freshrss_token) == "motdepasse"


def test_vider_l_adresse_efface_le_mot_de_passe(monkeypatch, session, user, config):
    _enregistrer(monkeypatch, session, user, "")
    session.refresh(config)
    assert config.freshrss_token == ""


# ── F : clé API et vue lecteur ─────────────────────────────────────────────────

def test_l_utilisateur_regenere_sa_cle_api(session, user):
    asyncio.run(settings_mod.regen_own_key(user=user, session=session))
    session.refresh(user)
    nouvelle = decrypt(user.api_key)
    assert nouvelle != "ancienne" and user.api_key_hmac == hmac_key(nouvelle) != hmac_key("ancienne")


def test_la_vue_lecteur_n_ecrit_pas_dans_le_lien_d_un_autre_compte(monkeypatch, engine, session, user):
    autre = User(oidc_sub="b", api_key_hmac="b")
    lien = Link(user_id=user.id, url="https://a.example/", title="t")
    session.add_all([autre, lien])
    session.commit()

    async def _extrait(url):
        with Session(engine) as s:
            repris = s.exec(select(Link)).one()
            repris.user_id = s.exec(select(User.id).where(User.oidc_sub == "b")).one()
            s.add(repris)
            s.commit()
        return {"title": "x", "html": "<p>x</p>"}

    monkeypatch.setattr(reader, "_extract_reader", _extrait)
    session.refresh(lien)
    with pytest.raises(reader.HTTPException):
        asyncio.run(reader.extract_and_store_reader(session, lien))
