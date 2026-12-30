"""Le proxy sert les images SVG, mais jamais comme une page.

Un SVG peut porter du script. Dans <img>, il ne s'exécute pas ; ouvert directement,
il doit être téléchargé, et la CSP de la route l'empêche de toute façon d'agir.
"""
import asyncio
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app.models import User
from app.routes.links import net_guard, proxy

SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'


@pytest.mark.parametrize("ctype", ["image/svg+xml", "image/SVG+xml", "Image/Svg+Xml; charset=utf-8"])
def test_un_svg_est_servi_en_telechargement(monkeypatch, ctype):
    async def _public(url):
        return True

    monkeypatch.setattr(proxy, "_assert_public_url", _public)
    monkeypatch.setattr(net_guard, "_http_client", httpx.AsyncClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, headers={"content-type": ctype}, content=SVG))))
    proxy._img_cache.clear()

    async def _run():
        # La seconde réponse sort du cache : même protection.
        return [await proxy.proxy_image(
            request=type("R", (), {"headers": {}})(), url="https://img.example/a.svg",
            user=User(id=1, oidc_sub="s"), session=type("S", (), {"close": lambda self: None})()) for _ in range(2)]

    for reponse in asyncio.run(_run()):
        assert reponse.headers["content-type"] == "image/svg+xml"
        assert reponse.headers["content-disposition"].startswith("attachment")


def test_les_autres_images_restent_affichables():
    assert "content-disposition" not in proxy._image_response(b"i", "image/png", "e").headers


def test_la_reponse_reelle_porte_la_csp_du_proxy():
    from app.auth import get_current_user
    from app.main import app

    app.dependency_overrides[get_current_user] = lambda: User(id=1, oidc_sub="s")
    proxy._img_cache[proxy._cache_key(1, "https://img.example/a.svg")] = (time.time() + 60, "image/svg+xml", SVG)
    try:
        r = TestClient(app, base_url="https://testserver").get("/proxy/img", params={"url": "https://img.example/a.svg"})
    finally:
        app.dependency_overrides.clear()
        proxy._img_cache.clear()
    assert r.content == SVG
    csp = r.headers["content-security-policy"]
    assert "sandbox;" in csp and "default-src 'none'" in csp and "script-src" not in csp
    assert r.headers["x-content-type-options"] == "nosniff"
