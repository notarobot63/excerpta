"""Isolation entre comptes, et entre liens publics et privés.

Chaque test attaque une route réelle au nom de « mallory » en visant les données
d'« alice ». Retirer le filtre de propriétaire d'une de ces routes laissait
jusqu'ici toute la suite au vert.
"""
import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from app.auth import get_current_user
from app.crypto import encrypt, hmac_key
from app.csrf import csrf_protect
from app.database import get_session
from app.main import app
from app.models import Folder, Link, LinkTagLink, Tag, User
from app.routes.links import enrichment, reader

SECRET = "secret-alice"


@pytest.fixture
def monde(engine, monkeypatch):
    """(client connecté en mallory, identifiants d'alice)."""
    with Session(engine) as s:
        alice = User(oidc_sub="alice", name="alice", public_slug="alice")
        mallory = User(oidc_sub="mallory", name="mallory", public_slug="mallory",
                       api_key=encrypt("cle-m"), api_key_hmac=hmac_key("cle-m"))
        s.add_all([alice, mallory])
        s.flush()
        folder = Folder(user_id=alice.id, name="Dossier alice")
        tag = Tag(user_id=alice.id, name="tag-alice")
        s.add_all([folder, tag])
        s.flush()
        prive = Link(user_id=alice.id, url="https://a.example/prive", title=SECRET,
                     folder_id=folder.id, reader_html=f"<p>{SECRET}</p>")
        public = Link(user_id=alice.id, url="https://a.example/public", title="public-alice", is_public=True)
        sien = Link(user_id=mallory.id, url="https://m.example/", title="lien-mallory")
        s.add_all([prive, public, sien])
        s.flush()
        s.add(LinkTagLink(link_id=prive.id, tag_id=tag.id))
        ids = {"prive": prive.id, "public": public.id, "folder": folder.id, "tag": tag.id, "mallory": mallory.id}
        s.commit()

    def _session():
        with Session(engine) as s:
            yield s

    def _mallory():
        with Session(engine) as s:
            return s.get(User, ids["mallory"])

    async def _pas_de_reseau(*a, **k):
        return {}

    monkeypatch.setattr(enrichment, "_fetch_meta", _pas_de_reseau)
    monkeypatch.setattr(reader, "_extract_reader", _pas_de_reseau)
    app.dependency_overrides.update({
        get_session: _session, get_current_user: _mallory, csrf_protect: lambda: None})
    yield TestClient(app, follow_redirects=False), ids
    app.dependency_overrides.clear()


def _intact(engine, ids):
    with Session(engine) as s:
        lk = s.get(Link, ids["prive"])
        assert lk is not None, "le lien d'alice a été supprimé"
        assert (lk.title, lk.url, lk.folder_id, lk.is_public) == (
            SECRET, "https://a.example/prive", ids["folder"], False)
        assert [t.name for t in lk.tags] == ["tag-alice"]
        assert s.get(Folder, ids["folder"]).name == "Dossier alice"
        assert len(s.exec(select(Link).where(Link.url.like("https://a.example/%"))).all()) == 2


API = {"X-API-Key": "cle-m"}


@pytest.mark.parametrize("methode, chemin, corps", [
    ("GET", "/links/{prive}/edit", {}),
    ("GET", "/links/{prive}/read", {}),
    ("POST", "/links/{prive}/edit", {"data": {"url": "https://pwn.example", "title": "pwn", "tags": "", "folder_id": ""}}),
    ("POST", "/links/{prive}/delete", {"data": {}}),
    ("POST", "/links/{prive}/move", {"json": {"folder_id": None}}),
    ("POST", "/links/{prive}/archive", {}),
    ("GET", "/folders/{folder}/edit", {}),
    ("POST", "/folders/{folder}/edit", {"data": {"name": "pwn"}}),
    ("POST", "/folders/{folder}/rename", {"json": {"name": "pwn"}}),
    ("POST", "/folders/{folder}/delete", {"data": {"delete_links": "1"}}),
    ("POST", "/tags/{tag}/rename", {"json": {"name": "pwn"}}),
    ("POST", "/tags/{tag}/delete", {}),
    ("PATCH", "/api/v1/links/{prive}", {"json": {"is_public": True}, "headers": API}),
    ("DELETE", "/api/v1/links/{prive}", {"headers": API}),
    ("GET", "/api/v1/links/{prive}/reader", {"headers": API}),
])
def test_objet_d_un_autre_compte_introuvable(monde, engine, methode, chemin, corps):
    client, ids = monde
    r = client.request(methode, chemin.format(**ids), **corps)
    assert r.status_code == 404
    assert SECRET not in r.text
    _intact(engine, ids)


@pytest.mark.parametrize("chemin, corps", [
    ("/links/bulk-delete", lambda i: {"data": {"link_ids": [str(i["prive"])]}}),
    ("/links/bulk-move", lambda i: {"json": {"link_ids": [i["prive"]], "folder_id": None}}),
    ("/links/bulk-tag", lambda i: {"json": {"link_ids": [i["prive"]], "tags": "pwn"}}),
    ("/folders/reorder", lambda i: {"json": [{"id": i["folder"], "parent_id": None, "sort_order": 9}]}),
    ("/settings/purge-all", lambda i: {}),
    ("/settings/purge-freshrss", lambda i: {}),
])
def test_action_de_masse_sans_effet_sur_un_autre_compte(monde, engine, chemin, corps):
    client, ids = monde
    assert client.post(chemin, **corps(ids)).status_code < 400
    _intact(engine, ids)
    with Session(engine) as s:
        assert s.get(Folder, ids["folder"]).sort_order == 0


@pytest.mark.parametrize("chemin, entetes", [
    ("/", {}), ("/?q=secret", {}), ("/?tag=tag-alice", {}), ("/?group_id={folder}", {}),
    ("/settings/export", {}), ("/settings/check-links", {}), ("/tags", {}), ("/folders", {}),
    ("/api/v1/links", API), ("/api/v1/links?q=secret", API), ("/api/v1/links?tag=tag-alice", API),
    ("/api/v1/links?group_id={folder}", API), ("/api/v1/tags", API), ("/api/v1/folders", API),
])
def test_les_listes_ne_montrent_que_son_compte(monde, chemin, entetes):
    client, ids = monde
    r = client.get(chemin.format(**ids), headers=entetes)
    assert r.status_code == 200
    for fuite in (SECRET, "a.example", "Dossier alice"):
        assert fuite not in r.text
    if chemin in ("/", "/api/v1/links", "/settings/export"):
        assert "lien-mallory" in r.text, "la liste doit au moins montrer ses propres liens"


@pytest.mark.parametrize("chemin", ["/u/alice", "/u/alice?q=secret", "/u/alice?tag=tag-alice", "/u/alice/feed.xml"])
def test_la_page_publique_ne_montre_que_les_liens_publics(monde, chemin):
    client, _ = monde
    r = client.get(chemin)
    assert r.status_code == 200
    assert SECRET not in r.text and "a.example/prive" not in r.text
    if "?" not in chemin:
        assert "public-alice" in r.text
