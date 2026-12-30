"""Non-régression de l'audit de sécurité du 2026-12-30, lot 3 : limites, comptes, vie privée."""
import asyncio
import inspect
import logging
import time
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient
from sqlalchemy import event
from sqlmodel import Session, select

from app import database, netscape, templates_cfg
from app.crypto import encrypt, hmac_key
from app.http_limits import BodyLimitMiddleware, TextGZipMiddleware, install_log_sanitizer
from app.limits import MAX_FOLDER_DEPTH, MAX_TAG_LEN, MAX_TAGS_PER_LINK
from app.models import FeedImportConfig, Folder, Link, RetiredSlug, User
from app.routes import admin, api, feed_import, folders, freshrss, oidc, public, settings as st, tags
from app.routes.links import archive, crud, enrichment, net_guard, proxy
from app.utils import (build_folder_tree, folder_cumulative_counts, get_or_create_tags, retire_slug,
                       slug_taken, unique_public_slug)


@pytest.fixture
def user(session):
    u = User(oidc_sub="s", api_key=encrypt("k"), api_key_hmac=hmac_key("k"), public_slug="thomas")
    session.add(u)
    session.commit()
    session.refresh(u)
    return u


# ── 1 : taille des requêtes ────────────────────────────────────────────────────

@pytest.fixture
def client_borne():
    app = FastAPI()
    lus = []

    @app.post("/{chemin:path}")
    async def _lit(request: Request, chemin: str):
        lus.append(len(await request.body()))
        return {}

    app.add_middleware(BodyLimitMiddleware)
    return TestClient(app), lus


@pytest.mark.parametrize("morceaux", [False, True])
def test_un_corps_trop_gros_est_refuse_sans_etre_lu(client_borne, morceaux):
    client, lus = client_borne
    corps = b"x" * (3 * 1024 * 1024)
    # Par morceaux : sans Content-Length, la taille n'est connue qu'à la lecture.
    envoi = iter([corps[i:i + 65536] for i in range(0, len(corps), 65536)]) if morceaux else corps
    assert client.post("/api/v1/links", content=envoi).status_code == 413
    assert lus == []


def test_un_corps_normal_et_un_import_passent(client_borne):
    client, lus = client_borne
    assert client.post("/links/add", content=b"x" * 200_000).status_code == 200
    assert client.post("/settings/import", content=b"x" * (10 * 1024 * 1024)).status_code == 200
    assert lus == [200_000, 10 * 1024 * 1024]


def test_l_application_borne_le_corps_avant_l_authentification():
    from app.main import app
    client = TestClient(app, base_url="https://testserver")
    reponse = client.post("/api/v1/links", content=b"x" * (3 * 1024 * 1024),
                          headers={"content-type": "application/json"})
    assert reponse.status_code == 413
    assert "img-src 'self' data:;" in reponse.headers["content-security-policy"]


# ── 2, 6, 12 : listes sans copie lecteur, routes lourdes hors de la boucle ──────

@pytest.fixture
def requetes(engine):
    vues = []

    def _note(conn, cursor, statement, *a):
        vues.append(statement)

    event.listen(engine, "before_cursor_execute", _note)
    yield vues
    event.remove(engine, "before_cursor_execute", _note)


def _charge_le_lecteur(requetes):
    return [r for r in requetes if "links.reader_html" in r.split("FROM")[0]]


@pytest.fixture
def lien(session, user):
    lk = Link(user_id=user.id, url="https://a.example/", title="Titre", is_public=True, reader_html="<p>x</p>",
              note="100% sûr")
    session.add_all([lk, Link(user_id=user.id, url="https://b.example/", title="Autre", is_public=True)])
    session.commit()
    session.expire_all()
    return lk


def _contexte(monkeypatch, module):
    vu = {}
    monkeypatch.setattr(module.templates, "TemplateResponse", lambda req, nom, ctx, **k: vu.update(ctx))
    return vu


def test_les_listes_ne_chargent_pas_la_copie_lecteur(monkeypatch, session, user, lien, requetes):
    lien_id = lien.id
    requetes.clear()
    ctx = _contexte(monkeypatch, crud)
    crud.list_links(request=SimpleNamespace(query_params={}, headers={}), q=None, tag=None, group_id=None, page=1,
                    user=user, session=session)
    assert ctx["reader_ids"] == {lien_id} and len(ctx["links"]) == 2
    rendu = api.api_list_links(q=None, tag=None, group_id=None, page=1, per_page=30, user=user, session=session)
    assert {l["url"]: l["has_reader"] for l in rendu["links"]} == {"https://a.example/": True, "https://b.example/": False}
    public.public_links(slug="thomas", request=None, q=None, tag=None, session=session)
    st.export_links(user=user, session=session)
    st.rebuild_fts(user=user, session=session)
    assert _charge_le_lecteur(requetes) == []


@pytest.mark.parametrize("route", [public.public_links, public.public_feed, crud.list_links, api.api_list_links,
                                   st.export_links, st.rebuild_fts, tags.rename_tag, tags.delete_tag])
def test_les_routes_lourdes_ne_tournent_pas_sur_la_boucle(route):
    assert not inspect.iscoroutinefunction(route)


def test_la_recherche_publique_ne_prend_pas_les_jokers_au_mot(monkeypatch, session, user, lien):
    ctx = _contexte(monkeypatch, public)
    for q, attendus in [("100%", 1), ("%", 1), ("_", 0), ("titre", 1)]:
        public.public_links(slug="thomas", request=None, q=q, tag=None, session=session)
        assert len(ctx["links"]) == attendus, q
    public.public_links(slug="thomas", request=None, q="%a" * 50_000, tag=None, session=session)
    assert len(ctx["q"]) <= 200


# ── 3, 5 : longueurs ───────────────────────────────────────────────────────────

def test_une_adresse_geante_est_refusee_sans_etre_analysee():
    debut = time.perf_counter()
    assert not net_guard._safe_url("https://" + "\u0301\u0327" * 500_000 + ".example/")
    assert time.perf_counter() - debut < 0.1
    assert net_guard._safe_url("https://a.example/" + "x" * 1900)


def test_etiquettes_et_dossiers_ont_une_longueur_maximale(session, user):
    [etiquette] = get_or_create_tags(session, user.id, ["x" * 10_000])
    assert len(etiquette.name) == MAX_TAG_LEN
    with pytest.raises(HTTPException) as exc:
        tags.rename_tag(tag_id=etiquette.id, body=tags.RenameTagBody(name="y" * 500), user=user, session=session)
    assert exc.value.status_code == 422
    with pytest.raises(HTTPException):
        folders._validate_name("z" * 500)


def test_la_recherche_est_bornee():
    assert crud._fts_escape("a " * 5000) == '"a"*'
    assert crud._fts_escape(" ".join(f"m{i}" for i in range(500))).count("*") == 10
    assert crud._fts_escape("deux mots") == '"deux"* "mots"*'


# ── 4 : import ─────────────────────────────────────────────────────────────────

def _favoris(profondeur, liens, attrs=""):
    return ("<!DOCTYPE NETSCAPE-Bookmark-file-1><DL>"
            + "".join(f"<DT><H3>d{i}</H3><DL>" for i in range(profondeur))
            + "".join(f'<DT><A HREF="https://a.example/{i}"{attrs}>t{i}</A>' for i in range(liens)))


def test_un_import_piege_reste_petit():
    items = netscape.parse_bookmarks(_favoris(20_000, 11_000))
    assert len(items) == netscape.MAX_ITEMS
    assert max(len(i["folder_path"]) for i in items) == MAX_FOLDER_DEPTH
    tags_ = ",".join(f"e{i}" for i in range(500))
    assert len(netscape.parse_bookmarks(_favoris(0, 1, f' TAGS="{tags_}"'))[0]["tags"]) == MAX_TAGS_PER_LINK


def test_les_dossiers_fermes_au_dela_de_la_profondeur_ne_decalent_pas_la_suite():
    n = MAX_FOLDER_DEPTH + 5
    html = _favoris(n, 1) + "</DL>" * n + '<DT><A HREF="https://a.example/fin">f</A>'
    assert netscape.parse_bookmarks(html)[-1]["folder_path"] == ()


def test_l_import_respecte_le_plafond_de_dossiers(monkeypatch, engine, session, user):
    monkeypatch.setattr(st, "MAX_FOLDERS", 3)
    crees, _ = st._import_bookmarks(engine, user.id, _favoris(10, 2))
    assert len(crees) == 2 and len(session.exec(select(Folder)).all()) == 3


def test_l_import_s_arrete_si_le_compte_disparait(engine, session, user):
    user.is_active = False
    session.add(user)
    session.commit()
    assert st._import_bookmarks(engine, user.id, _favoris(0, 3)) == ([], 3)


# ── 7 : dossiers et flux ───────────────────────────────────────────────────────

def test_une_arborescence_profonde_ou_large_reste_rapide():
    chaine = [Folder(id=i, user_id=1, name=f"d{i}", parent_id=i - 1 or None) for i in range(1, 5001)]
    debut = time.perf_counter()
    arbre = build_folder_tree(chaine)
    assert [d for _, d in arbre] == list(range(5000))
    assert folder_cumulative_counts(chaine, {5000: 2, 1: 1})[1] == 3
    build_folder_tree([Folder(id=i, user_id=1, name=f"d{i}") for i in range(1, 5001)])
    assert time.perf_counter() - debut < 2


def test_les_compteurs_cumules_separent_les_branches():
    #  1 ─ 2 ─ 3      4 ─ 5
    liste = [Folder(id=i, user_id=1, name=str(i), parent_id=p) for i, p in [(1, None), (2, 1), (3, 2), (4, None), (5, 4)]]
    assert folder_cumulative_counts(liste, {1: 1, 2: 10, 3: 100, 5: 7}) == {1: 111, 2: 110, 3: 100, 4: 7, 5: 7}


def test_plafonds_de_dossiers_et_de_flux(monkeypatch, session, user):
    def _ajoute(parent=None):
        return asyncio.run(folders.add_folder(name="d", is_public=None, parent_id=parent, user=user, session=session))

    parent = None
    for _ in range(MAX_FOLDER_DEPTH):
        _ajoute(str(parent) if parent else None)
        parent = session.exec(select(Folder.id).order_by(Folder.id.desc())).first()
    with pytest.raises(HTTPException) as exc:
        _ajoute(str(parent))
    assert exc.value.status_code == 400
    monkeypatch.setattr(folders, "MAX_FOLDERS", MAX_FOLDER_DEPTH)
    with pytest.raises(HTTPException):
        _ajoute()

    async def _public(url):
        return True

    monkeypatch.setattr(feed_import, "_assert_public_url", _public)
    monkeypatch.setattr(feed_import, "_MAX_FEEDS", 1)
    session.add(FeedImportConfig(user_id=user.id, feed_url=encrypt("https://f.example/")))
    session.commit()
    with pytest.raises(HTTPException) as exc:
        asyncio.run(feed_import.feed_import_add(feed_url="https://g.example/", group_name="G", interval_minutes=30,
                                                current_user=user, session=session))
    assert "feeds" in exc.value.detail


# ── 8, 10, 13 : comptes ────────────────────────────────────────────────────────

def test_un_identifiant_de_compte_n_est_jamais_repris(session, user):
    ancien = user.id
    session.delete(user)
    session.commit()
    suivants = [User(oidc_sub="b"), User(oidc_sub="c")]
    session.add_all(suivants)
    session.commit()
    assert sorted(u.id for u in suivants) == [ancien + 1, ancien + 2]


@pytest.fixture
def chef(session, user):
    c = User(oidc_sub="chef", is_admin=True)
    session.add(c)
    session.commit()
    return c


def test_desactiver_un_compte_revoque_sa_cle_api(session, user, chef):
    for _ in range(2):  # désactivation puis réactivation
        asyncio.run(admin.toggle_active(uid=user.id, admin=chef, session=session))
    session.refresh(user)
    assert user.is_active and user.api_key_hmac != hmac_key("k")


def test_admin_email_ne_rend_pas_des_droits_retires(monkeypatch, session, user, chef):
    monkeypatch.setattr(oidc.settings, "admin_email", "a@b.example")
    user.email = "a@b.example"
    oidc._maybe_promote_admin(session, user, is_new=False, email_verified=True)
    assert user.is_admin
    session.commit()
    asyncio.run(admin.toggle_admin(uid=user.id, admin=chef, session=session))
    oidc._maybe_promote_admin(session, user, is_new=False, email_verified=True)
    assert not user.is_admin
    asyncio.run(admin.toggle_admin(uid=user.id, admin=chef, session=session))
    assert user.is_admin and not user.admin_revoked


def test_une_ancienne_adresse_publique_reste_reservee(session, user, chef, lien):
    retire_slug(session, user.id, "thomas")
    user.public_slug = "nouveau"
    session.commit()
    assert slug_taken(session, "thomas", chef.id) and not slug_taken(session, "thomas", user.id)
    assert unique_public_slug(session, "Thomas", chef.id) != "thomas"
    uid = user.id
    asyncio.run(admin.delete_user(uid=uid, admin=chef, session=session))
    assert slug_taken(session, "nouveau", chef.id)
    assert session.get(RetiredSlug, "nouveau").user_id == uid


def test_l_archivage_en_masse_s_arrete_avec_le_compte(monkeypatch, engine, session, user):
    vus = []

    async def _archive(lid, uid):
        vus.append(lid)

    monkeypatch.setattr(archive, "db_engine", engine)
    monkeypatch.setattr(archive, "_wayback_archive", _archive)
    user.is_active = False
    session.add(user)
    session.commit()
    asyncio.run(archive._archive_many(user.id, [1, 2]))
    assert vus == []


def test_migration_d_une_base_existante(monkeypatch, tmp_path):
    from sqlmodel import create_engine
    chemin = tmp_path / "vieille.db"
    moteur = create_engine(f"sqlite:///{chemin}")
    monkeypatch.setattr(database, "engine", moteur)
    monkeypatch.setattr(database.settings, "database_url", f"sqlite:///{chemin}")
    monkeypatch.setattr(database.settings, "oidc_issuer", "https://idp.example/")
    database.init_db()
    with moteur.begin() as con:  # base d'avant ce lot
        for sql in ("ALTER TABLE users DROP COLUMN admin_revoked", "DROP TABLE account_counter", "DROP TABLE retired_slugs",
                    "INSERT INTO users(id, oidc_sub, oidc_iss, email, name, api_key, api_key_hmac, theme, is_admin, is_active,"
                    " public_page_title, tags_enabled, folders_enabled, session_version, created_at)"
                    " VALUES (7,'vieux','','','V','k','h','light',1,1,'t',1,1,0,'2026-01-01 00:00:00'),"
                    " (8,'demo:x','','','D','k','h2','light',0,1,'t',1,1,0,'2026-01-01 00:00:00')"):
            con.exec_driver_sql(sql)
    database.init_db()
    database.bind_known_issuer()
    with Session(moteur) as s:
        assert {u.oidc_sub: (u.oidc_iss, u.admin_revoked) for u in s.exec(select(User))} == {
            "vieux": ("https://idp.example", False), "demo:x": ("", False)}
        nouveau = User(oidc_sub="n")
        s.add(nouveau)
        s.commit()
        assert nouveau.id == 9


# ── 9 : petits correctifs ──────────────────────────────────────────────────────

def test_un_article_piege_n_arrete_pas_la_synchro():
    assert freshrss._parse_item({"summary": {"content": "&#" + "9" * 5000 + ";"}}) == ("", "")
    assert feed_import._html_text("&#" + "9" * 5000 + ";") == ""


def test_les_images_du_proxy_ne_sont_pas_recompressees():
    from starlette.responses import Response

    app = FastAPI()
    for chemin in ("/proxy/img", "/page"):
        app.add_api_route(chemin, lambda: Response(b"x" * 5000, media_type="image/png" if chemin == "/x" else "text/html"))
    app.add_middleware(TextGZipMiddleware, minimum_size=1024)
    client = TestClient(app)
    assert "content-encoding" not in client.get("/proxy/img").headers
    assert client.get("/page").headers["content-encoding"] == "gzip"


def test_un_serveur_qui_distille_ses_octets_est_coupe(monkeypatch):
    class _Lent(httpx.AsyncByteStream):
        async def __aiter__(self):
            while True:
                await asyncio.sleep(0.02)
                yield b"x"

    async def _public(url):
        return True

    monkeypatch.setattr(net_guard, "_assert_public_url", _public)
    monkeypatch.setattr(net_guard, "_TOTAL_DEADLINE", 0.2)
    monkeypatch.setattr(net_guard, "_http_client", httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, stream=_Lent()))))
    debut = time.perf_counter()
    with pytest.raises(TimeoutError):
        asyncio.run(net_guard.safe_request("GET", "https://a.example/"))
    assert time.perf_counter() - debut < 3


def test_des_paragraphes_imbriques_ne_coutent_presque_rien():
    debut = time.perf_counter()
    enrichment._parse_meta("<p>" * 20_000, "https://a.example/")
    assert time.perf_counter() - debut < 5
    meta = enrichment._parse_meta(f"<p>court</p><p>{'mot ' * 200}</p>", "https://a.example/")
    assert meta["description"].startswith("mot mot") and len(meta["description"]) <= 400


def test_une_valeur_distante_n_ecrit_pas_de_fausse_ligne_de_journal(caplog):
    install_log_sanitizer()
    logging.getLogger("excerpta.test").warning("échec : %s (%d)", "a\nERROR faux", 3)
    assert caplog.messages == ["échec : a\\nERROR faux (3)"]


def test_le_glisser_deposer_n_accepte_pas_de_texte_etranger():
    from pathlib import Path
    assert "getData(" not in Path("app/templates/base.html").read_text()


# ── 13, 14 : images ────────────────────────────────────────────────────────────

def test_le_cache_d_images_est_propre_a_chaque_compte(monkeypatch):
    appels = []

    async def _public(url):
        return True

    monkeypatch.setattr(proxy, "_assert_public_url", _public)
    monkeypatch.setattr(net_guard, "_http_client", httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: appels.append(1) or httpx.Response(200, headers={"content-type": "image/png"}, content=b"i"))))
    proxy._img_cache.clear()

    async def _run():
        for uid in (1, 1, 2):
            await proxy.proxy_image(request=SimpleNamespace(headers={}), url="https://a.example/i.png",
                                    user=User(id=uid, oidc_sub="s"), session=SimpleNamespace(close=lambda: None))

    asyncio.run(_run())
    assert len(appels) == 2


def test_les_images_du_lecteur_passent_par_le_proxy():
    rendu = str(templates_cfg._reader_images(
        '<p>a</p><img src="https://t.example/i.png?a=1&amp;b=2" alt="x src=> y"><img alt="z" src="/static/i.png">'))
    assert 'src="/proxy/img?url=https%3A%2F%2Ft.example%2Fi.png%3Fa%3D1%26b%3D2" loading="lazy" alt="x src=> y"' in rendu
    assert '<img alt="z" src="/static/i.png">' in rendu and "//t.example" not in rendu


def test_les_images_des_notes_passent_par_le_proxy():
    note = '![une "image"](https://t.example/i.png)'
    assert 'src="/proxy/img?url=https%3A%2F%2Ft.example%2Fi.png"' in templates_cfg.templates.env.filters["markdown"](note)
    publique = templates_cfg.templates.env.filters["markdown_public"](note + " ![<script>](https://t.example/j.png)")
    assert "<img" not in publique and "<script>" not in publique
    assert '<a href="https://t.example/i.png">' in publique


def test_un_visiteur_de_demo_ne_charge_que_les_images_de_ses_liens(monkeypatch, session):
    monkeypatch.setattr(proxy, "is_demo_user", lambda u: True)

    async def _public(url):
        return False  # le contrôle d'appartenance est passé : 400 au lieu de 404

    monkeypatch.setattr(proxy, "_assert_public_url", _public)
    u = User(oidc_sub="demo:x")
    session.add(u)
    session.commit()
    session.add(Link(user_id=u.id, url="https://a.example/", reader_html='<img src="https://t.example/i?a=1&amp;b=2">',
                     note="![](https://t.example/n.png)"))
    session.commit()
    for url, code in [("https://t.example/i?a=1&b=2", 400), ("https://t.example/n.png", 400), ("https://t.example/z.png", 404)]:
        with pytest.raises(HTTPException) as exc:
            asyncio.run(proxy.proxy_image(request=SimpleNamespace(headers={}), url=url, user=u, session=session))
        assert exc.value.status_code == code, url
