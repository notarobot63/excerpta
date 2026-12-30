"""Préchauffage du cache d'images et proxy d'images (favicons/vignettes)."""
import asyncio
import hashlib
import time
from collections import OrderedDict

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import func, or_
from sqlmodel import Session, select

from ...auth import get_current_user
from ...database import engine as db_engine, get_session
from ...demo import is_demo_user
from ...models import Link, User
from ...ratelimit import rate_limit
from .constants import MAX_URL_LEN
from .net_guard import _TooLarge, _assert_public_url, _read_limited, _safe_stream, _safe_url

router = APIRouter()

_IMG_CACHE_TTL = 86400
_IMG_CACHE_MAX = 1000
# Le plafond en nombre d'entrées ne borne pas la mémoire : 1000 images de 10 Mo
# font 10 Go. Un second plafond, en octets cumulés, évince jusqu'à repasser
# dessous. Les deux servent : l'un limite le nombre d'objets, l'autre l'empreinte.
_IMG_CACHE_MAX_BYTES = 128 * 1024 * 1024
_img_cache: OrderedDict = OrderedDict()
_img_cache_bytes = 0
_img_cache_lock = asyncio.Lock()

_MAX_IMG_BYTES = 10 * 1024 * 1024   # 10 Mo pour une image proxifiée
# Liens dont on précharge les images au démarrage (les plus récents)
_WARMUP_MAX_LINKS = 500
# Liste fermée, comparée à l'identique. Un contrôle par préfixe laissait passer
# « image/png, text/html », que le navigateur lit comme du HTML : la page
# s'exécutait sur notre origine (audit 12-30).
_SVG = "image/svg+xml"
_IMG_TYPES = frozenset({
    "image/png", "image/apng", "image/jpeg", "image/jpg", "image/pjpeg", "image/gif", "image/webp", "image/avif",
    "image/bmp", "image/x-ms-bmp", "image/x-icon", "image/vnd.microsoft.icon", "image/ico", "image/icon",
    "image/jxl", "image/heic", "image/heif", "image/tiff", _SVG,
})


def _image_type(resp) -> str | None:
    """Type de l'image, ou None si ce n'est pas exactement un type autorisé."""
    ctype = resp.headers.get("content-type", "image/jpeg").split(";")[0].strip().lower()
    return ctype if ctype in _IMG_TYPES else None


def _image_response(content: bytes, content_type: str, etag: str) -> Response:
    headers = {"Cache-Control": "public, max-age=86400", "ETag": etag, "Cross-Origin-Resource-Policy": "cross-origin"}
    if content_type == _SVG:
        # Un SVG peut porter du script. Dans une balise <img>, aucun navigateur ne
        # l'exécute ; ouvert directement, il est téléchargé au lieu d'être affiché, et
        # la CSP `sandbox` de cette route (app/main.py) le neutraliserait de toute façon.
        headers["Content-Disposition"] = 'attachment; filename="image.svg"'
    return Response(content=content, media_type=content_type, headers=headers)


def _cache_key(user_id: int, url: str) -> tuple:
    """Une entrée par compte : partagée, la rapidité de la réponse révélait qu'un
    autre compte avait chargé cette image."""
    return (user_id, url)


def _cache_store(url, expiry: float, content_type: str | None, content: bytes | None) -> None:
    """Insère une entrée et évince les plus anciennes (appelant : verrou tenu)."""
    global _img_cache_bytes
    previous = _img_cache.pop(url, None)
    if previous and previous[2]:
        _img_cache_bytes -= len(previous[2])
    _img_cache[url] = (expiry, content_type, content)
    _img_cache_bytes += len(content) if content else 0
    while _img_cache and (len(_img_cache) > _IMG_CACHE_MAX or _img_cache_bytes > _IMG_CACHE_MAX_BYTES):
        _, evicted = _img_cache.popitem(last=False)
        if evicted[2]:
            _img_cache_bytes -= len(evicted[2])


def _cache_drop(url) -> None:
    """Retire une entrée (appelant : verrou tenu)."""
    global _img_cache_bytes
    entry = _img_cache.pop(url, None)
    if entry and entry[2]:
        _img_cache_bytes -= len(entry[2])


async def warm_img_cache() -> None:
    """Précharge les images des liens les plus récents, tous comptes confondus.

    Borné à _WARMUP_MAX_LINKS : sans plafond, une base un peu fournie faisait
    sortir des dizaines de milliers de requêtes à chaque démarrage, pour un
    cache dont la contenance est de toute façon limitée. Les liens récents sont
    ceux qu'on affiche en premier, donc ceux dont le préchauffage sert.
    """
    await asyncio.sleep(10)
    with Session(db_engine) as db:
        rows = db.exec(
            select(Link.user_id, Link.favicon_url, Link.thumbnail_url)
            .where(func.length(Link.favicon_url) <= MAX_URL_LEN, func.length(Link.thumbnail_url) <= MAX_URL_LEN)
            .order_by(Link.created_at.desc())
            .limit(_WARMUP_MAX_LINKS)
        ).all()
    urls: set = set()
    for row in rows:
        if row.favicon_url:
            urls.add((row.user_id, row.favicon_url))
        if row.thumbnail_url:
            urls.add((row.user_id, row.thumbnail_url))
    sem = asyncio.Semaphore(8)

    async def _fetch(user_id: int, url: str) -> None:
        key = _cache_key(user_id, url)
        async with sem:
            async with _img_cache_lock:
                cached = _img_cache.get(key)
                if cached and time.time() < cached[0]:
                    return
            try:
                if not await _assert_public_url(url):
                    return
                async with _safe_stream("GET", url, headers={
                    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0",
                    "Accept": "image/avif,image/webp,image/png,image/*;q=0.8,*/*;q=0.5",
                }, timeout=5) as resp:
                    if resp.status_code != 200:
                        return
                    ct = _image_type(resp)
                    if not ct:
                        return
                    content = await _read_limited(resp, _MAX_IMG_BYTES)
                async with _img_cache_lock:
                    _cache_store(key, time.time() + _IMG_CACHE_TTL, ct, content)
            except Exception:
                pass

    url_list = list(urls)
    for i in range(0, len(url_list), 50):
        await asyncio.gather(*[_fetch(*u) for u in url_list[i:i + 50]])
        await asyncio.sleep(0)


@router.get("/proxy/img", dependencies=[Depends(rate_limit(300, 60))])
async def proxy_image(
    request: Request,
    url: str,
    user: User = Depends(get_current_user),
    session: Session = Depends(get_session, scope="function"),
):
    if not _safe_url(url):
        raise HTTPException(status_code=400)
    # Un visiteur de démo anonyme ne fait passer par le serveur que les images
    # de ses propres liens, pas n'importe quelle URL publique.
    if is_demo_user(user) and not session.exec(
        select(Link.id).where(Link.user_id == user.id,
                              or_(Link.favicon_url == url, Link.thumbnail_url == url,
                                  func.instr(Link.note, url) > 0,
                                  func.instr(Link.reader_html, url.replace("&", "&amp;")) > 0)).limit(1)
    ).first():
        raise HTTPException(status_code=404)
    key = _cache_key(user.id, url)
    # Pas besoin de la DB au-delà, et cette route est appelée en rafale
    # (une par vignette de lien) au chargement d'une page.
    session.close()
    etag = hashlib.md5(url.encode()).hexdigest()
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304)
    cached = _img_cache.get(key)
    if cached:
        expiry, content_type, content = cached
        if time.time() < expiry:
            async with _img_cache_lock:
                _img_cache.move_to_end(key)
            if content is None:
                raise HTTPException(status_code=404)
            return _image_response(content, content_type, etag)
        async with _img_cache_lock:
            _cache_drop(key)

    if not await _assert_public_url(url):
        raise HTTPException(status_code=400)
    try:
        async with _safe_stream("GET", url, headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0",
            "Accept": "image/avif,image/webp,image/png,image/*;q=0.8,*/*;q=0.5",
        }, timeout=5) as resp:
            if resp.status_code != 200:
                async with _img_cache_lock:
                    _cache_store(key, time.time() + 3600, None, None)
                raise HTTPException(status_code=404)
            content_type = _image_type(resp)
            if not content_type:
                raise HTTPException(status_code=415)
            try:
                content = await _read_limited(resp, _MAX_IMG_BYTES)
            except _TooLarge:
                raise HTTPException(status_code=413)
        async with _img_cache_lock:
            _cache_store(key, time.time() + _IMG_CACHE_TTL, content_type, content)
        return _image_response(content, content_type, etag)
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(status_code=502)
