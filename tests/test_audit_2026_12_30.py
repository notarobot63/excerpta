"""Non-régression de l'audit de sécurité du 2026-12-30 (lots A à D)."""
import asyncio
import gzip
import time
import zlib

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.auth import get_current_user
from app.csrf import csrf_protect
from app.database import get_session
from app.main import app
from app.models import User
from app.routes import freshrss as freshrss_mod
from app.routes.links import net_guard, proxy
from app.routes.links.net_guard import _read_limited, _TooLarge, decode_html


class _Stream(httpx.AsyncByteStream):
    """Corps réellement lu sur le fil, contrairement à `Response(content=…)`."""

    def __init__(self, *chunks):
        self.chunks = chunks

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk


def _reponse(*chunks, **headers):
    return httpx.Response(200, headers={k.replace("_", "-"): v for k, v in headers.items()}, stream=_Stream(*chunks))


# ── A : proxy d'images ─────────────────────────────────────────────────────────

def _proxifie(monkeypatch, ctype):
    async def _public(url):
        return True

    monkeypatch.setattr(proxy, "_assert_public_url", _public)
    monkeypatch.setattr(net_guard, "_http_client", httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, headers={"content-type": ctype}, content=b"corps"))))
    req = type("R", (), {"headers": {}})()
    db = type("S", (), {"close": lambda self: None})()
    return asyncio.run(proxy.proxy_image(request=req, url=f"https://img.example/{hash(ctype)}", user=User(id=1, oidc_sub="s"), session=db))


@pytest.mark.parametrize("ctype", [
    "image/png, text/html", "image/png,text/javascript", "image/png text/html", "image/", "image/inconnu", "text/html",
])
def test_proxy_refuse_un_type_qui_n_est_pas_exactement_une_image(monkeypatch, ctype):
    with pytest.raises(HTTPException) as exc:
        _proxifie(monkeypatch, ctype)
    assert exc.value.status_code == 415


@pytest.mark.parametrize("ctype", ["image/png", "Image/JPEG; charset=binary", "image/vnd.microsoft.icon"])
def test_proxy_sert_toujours_les_images(monkeypatch, ctype):
    assert _proxifie(monkeypatch, ctype).body == b"corps"


def test_la_csp_du_proxy_interdit_tout_script():
    client = TestClient(app, base_url="https://testserver", follow_redirects=False)
    csp = client.get("/proxy/img?url=x").headers["content-security-policy"]
    assert "sandbox" in csp and "default-src 'none'" in csp and "script-src" not in csp
    assert "script-src 'self'" in client.get("/robots.txt").headers["content-security-policy"]


# ── B : décodage des pages ─────────────────────────────────────────────────────

@pytest.mark.parametrize("ctype, body", [
    ("text/html", b"<metaxcharset=" * 40_000),
    ("text/html", b"<meta charset" * 40_000),
    ("text/html", b"<?xml " * 90_000),
    ("text/html", b"<meta charset=punycode>x-" + b"a" * 500_000),
    ("text/html; charset=punycode", b"x-" + b"a" * 500_000),
])
def test_une_page_piegee_se_decode_vite(ctype, body):
    debut = time.perf_counter()
    decode_html(httpx.Response(200, headers={"content-type": ctype}, content=b""), body)
    assert time.perf_counter() - debut < 1


@pytest.mark.parametrize("body, attendu", [
    ("<meta charset=\"windows-1252\">Été €".encode("cp1252"), "Été €"),
    ("<meta http-equiv='Content-Type' content='text/html; charset=iso-8859-15'>Œuvre".encode("iso8859-15"), "Œuvre"),
    ("<?xml version='1.0' encoding='iso-8859-1'?><html>Été".encode("latin-1"), "Été"),
    ("<meta charset=shift_jis>日本".encode("shift_jis"), "日本"),
    ("<meta charset=utf-16>Été".encode(), "Été"),
    ("Été sans déclaration".encode(), "Été"),
    ("Été sans déclaration".encode("cp1252"), "Été"),
    ("\ufeffÉté".encode("utf-16"), "Été"),
    # Préfixe coupé au milieu d'un caractère : toujours de l'UTF-8.
    ("Été é".encode()[:-1], "Été "),
])
def test_les_encodages_du_web_restent_lus(body, attendu):
    resp = httpx.Response(200, headers={"content-type": "text/html"}, content=b"")
    assert attendu in decode_html(resp, body)


def test_freshrss_ignore_le_codec_choisi_par_le_serveur():
    corps = b"SID=x\nAuth=jeton\n"
    resp = httpx.Response(200, headers={"content-type": "text/plain; charset=utf-16"}, content=corps)
    assert freshrss_mod._plain_text(resp).splitlines()[1] == "Auth=jeton"


# ── C : décompression ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("encodage, bombe", [
    ("gzip", gzip.compress(b"\0" * 50_000_000)),
    ("deflate", zlib.compress(b"\0" * 50_000_000)),
])
def test_une_bombe_est_coupee_avant_d_etre_deployee(monkeypatch, encodage, bombe):
    tailles = []
    original = net_guard._BoundedInflate.decode

    def _espion(self, data, limit):
        out = original(self, data, limit)
        tailles.append(len(out))
        return out

    monkeypatch.setattr(net_guard._BoundedInflate, "decode", _espion)
    with pytest.raises(_TooLarge):
        asyncio.run(_read_limited(_reponse(bombe, content_encoding=encodage), 1000))
    assert max(tailles) <= 1001


def test_les_couches_de_compression_empilees_sont_refusees():
    corps = gzip.compress(gzip.compress(b"x"))
    with pytest.raises(httpx.DecodingError):
        asyncio.run(_read_limited(_reponse(corps, content_encoding="gzip, gzip"), 1000))


_TEXTE = b"Bonjour tout le monde. " * 400


@pytest.mark.parametrize("encodage, corps", [
    ("gzip", gzip.compress(_TEXTE)),
    ("GZIP", gzip.compress(_TEXTE)),
    ("deflate", zlib.compress(_TEXTE)),
    ("deflate", zlib.compress(_TEXTE)[2:-4]),  # sans enveloppe zlib
    ("identity", _TEXTE),
    ("", _TEXTE),
])
def test_une_reponse_compressee_normale_est_lue(encodage, corps):
    morceaux = [corps[i:i + 7] for i in range(0, len(corps), 7)]
    assert asyncio.run(_read_limited(_reponse(*morceaux, content_encoding=encodage), len(_TEXTE))) == _TEXTE


# ── D : corps jamais terminé ───────────────────────────────────────────────────

@pytest.mark.parametrize("chemin, ctype", [
    ("/links/bulk-delete", b"application/x-www-form-urlencoded"),
    ("/folders/reorder", b"application/json"),
])
def test_un_corps_inacheve_ne_prend_pas_de_connexion(chemin, ctype):
    ouvertures = []

    def _session():
        ouvertures.append(1)
        yield None

    app.dependency_overrides = {get_session: _session, csrf_protect: lambda: None,
                                get_current_user: lambda: ouvertures.append(1)}

    async def _run():
        entame, envoye = asyncio.Event(), []

        async def receive():
            if entame.is_set():
                await asyncio.Event().wait()  # le client n'envoie jamais la suite
            entame.set()
            return {"type": "http.request", "body": b"[", "more_body": True}

        async def send(message):
            envoye.append(message)

        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "path": chemin,
                 "raw_path": chemin.encode(), "query_string": b"", "root_path": "", "scheme": "http",
                 "headers": [(b"host", b"testserver"), (b"content-type", ctype)],
                 "client": ("127.0.0.1", 1), "server": ("testserver", 80)}
        tache = asyncio.create_task(app(scope, receive, send))
        await asyncio.wait_for(entame.wait(), 5)
        await asyncio.sleep(0.2)
        assert not envoye, "la requête doit être en attente du corps"
        tache.cancel()
        await asyncio.gather(tache, return_exceptions=True)

    try:
        asyncio.run(_run())
    finally:
        app.dependency_overrides = {}
    assert ouvertures == []
