import asyncio
import logging
import re
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.datastructures import Headers
from starlette.middleware.sessions import SessionMiddleware
from starlette.responses import PlainTextResponse

from .auth import NotAuthenticated
from .config import settings
from .csrf import csrf_protect
from .database import bind_known_issuer, cleanup_freshrss_tag, fail_interrupted_archives, init_db
from .demo import forbid_in_demo_dep
from .i18n import LocaleMiddleware
from . import models  # noqa: F401
from .routes import auth as auth_router
from .routes import demo as demo_router
from .routes import links as links_router
from .routes import tags as tags_router
from .routes import folders as folders_router
from .routes import lang as lang_router
from .routes import oidc as oidc_router
from .routes import settings as settings_router
from .routes import public as public_router
from .routes import admin as admin_router
from .routes import api as api_router
from .routes.freshrss import settings_router as freshrss_settings_router
from .routes.freshrss import api_router as freshrss_api_router
from .routes.freshrss import sync_all_enabled
from .routes.feed_import import settings_router as feed_import_router, sync_due_feeds
from .http_limits import BodyLimitMiddleware, TextGZipMiddleware, install_log_sanitizer
from .routes.links import warm_img_cache, set_http_client as links_set_client
from .routes.links.net_guard import guarded_transport, no_cookies

logger = logging.getLogger("excerpta")
install_log_sanitizer()

_HOST_HEADER_RE = re.compile(r"^(?P<host>[A-Za-z0-9.-]+)(:(?P<port>\d{1,5}))?$")


class StrictHostMiddleware:
    # Valide le header Host au format `hostname[:port numérique]`. Contrairement
    # à TrustedHostMiddleware (qui ne fait qu'un split(":")[0] et ignore tout ce
    # qui suit, donc laisse passer "host:evil.attacker.example" ou
    # "host:99999999999999999"), on vérifie aussi la partie port : ces valeurs
    # font crasher la reconstruction de request.url plus loin dans la pile
    # Starlette (CVE-2026-48710 "BadHost").
    def __init__(self, app, allowed_hosts):
        self.app = app
        self.allowed_hosts = set(allowed_hosts)

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        host_header = Headers(scope=scope).get("host", "")
        match = _HOST_HEADER_RE.match(host_header)
        if not match or match.group("host") not in self.allowed_hosts:
            response = PlainTextResponse("Invalid host header", status_code=400)
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


async def _feed_import_loop():
    # Chaque flux a son intervalle : réveil chaque minute, seuls les flux échus partent.
    await asyncio.sleep(60)
    while True:
        try:
            await sync_due_feeds()
        except Exception:
            logger.exception("Error in the feed import loop")
        await asyncio.sleep(60)


async def _freshrss_loop():
    if settings.freshrss_sync_interval <= 0:
        # Sans ce cas, la boucle tournait sans pause. La synchro manuelle reste possible.
        logger.info("FRESHRSS_SYNC_INTERVAL <= 0: automatic FreshRSS sync disabled")
        return
    await asyncio.sleep(60)  # délai initial au démarrage
    while True:
        try:
            await sync_all_enabled()
        except Exception:
            logger.exception("Error in the FreshRSS sync loop")
        await asyncio.sleep(settings.freshrss_sync_interval * 60)


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with httpx.AsyncClient(
        follow_redirects=True,
        max_redirects=5,
        # Les limites vivent sur le transport dès qu'on en fournit un.
        transport=guarded_transport(limits=httpx.Limits(max_connections=50, max_keepalive_connections=20)),
        # Un proxy d'environnement ferait contrôler son IP au lieu de la cible.
        trust_env=False,
        cookies=no_cookies(),
    ) as http_client:
        # Client unique, injecté dans net_guard : freshrss et settings passent
        # tous deux par ses helpers (safe_request / _safe_stream) et n'ont donc
        # plus de client à eux.
        links_set_client(http_client)
        init_db()
        cleanup_freshrss_tag()
        fail_interrupted_archives()
        bind_known_issuer()
        task = asyncio.create_task(_freshrss_loop())
        task_warmup = asyncio.create_task(warm_img_cache())
        task_feeds = asyncio.create_task(_feed_import_loop())
        try:
            yield
        finally:
            task.cancel()
            task_warmup.cancel()
            task_feeds.cancel()
            for t in [task, task_warmup, task_feeds]:
                try:
                    await t
                except asyncio.CancelledError:
                    pass


app = FastAPI(
    title=settings.app_name,
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)


@app.exception_handler(OverflowError)
async def integer_out_of_range(request: Request, exc: OverflowError):
    # Un identifiant au-delà de 64 bits (chemin, paramètre ou corps JSON) passe
    # la validation `int` puis fait échouer SQLite : requête invalide, pas une panne.
    logger.warning("Entier hors plage sur %s", request.url.path, exc_info=exc)
    return JSONResponse(status_code=422, content={"detail": "Number out of range"})


_allowed_host = urlparse(settings.base_url).hostname or "localhost"
_extra_hosts = [h.strip() for h in settings.extra_allowed_hosts.split(",") if h.strip()]
# "testserver" = host par défaut du TestClient Starlette. Autorisé uniquement
# sous TESTING=1 : en production c'était un contournement du contrôle de Host.
if settings.testing:
    _extra_hosts.append("testserver")
# ATTENTION à l'ordre : Starlette insère chaque add_middleware en tête de pile,
# donc le DERNIER ajouté s'exécute en PREMIER. StrictHostMiddleware doit rester
# le dernier appel de ce bloc pour rejeter un Host invalide avant que la session
# ne soit déchiffrée et que la réponse ne soit compressée.
# Les deux `@app.middleware("http")` plus bas sont ajoutés après lui, donc
# s'exécutent AVANT : la réponse 400 d'un Host refusé porte ainsi les en-têtes
# de sécurité. Ils ne lisent que `request.url.path`, sans danger sur un Host
# malformé (vérifié par tests/test_strict_host.py).
# LocaleMiddleware est ajouté en premier, donc s'exécute en dernier : il lit la
# préférence de langue dans la session, qui doit déjà avoir été déchiffrée.
app.add_middleware(LocaleMiddleware)
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.secret_key,
    max_age=86400 * 7,
    same_site="lax",
    # Cookie de session jamais transmis en clair. Désactivable pour un accès
    # LAN en HTTP pur, où le flag Secure empêcherait toute connexion.
    https_only=settings.session_cookie_secure,
)
# Compression des réponses (HTML/CSS/JS/JSON) > 1 Ko
# sauf les images du proxy : déjà compressées, jusqu'à 10 Mo recompressés en vain
app.add_middleware(TextGZipMiddleware, minimum_size=1024)
app.add_middleware(BodyLimitMiddleware)
app.add_middleware(StrictHostMiddleware, allowed_hosts=[_allowed_host, *_extra_hosts])
app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")


@app.middleware("http")
async def block_unauthenticated_api_options(request: Request, call_next):
    # Starlette répond aux OPTIONS non enregistrées par un 405 + en-tête
    # Allow avant même que la dépendance d'auth (X-API-Key) ne s'exécute,
    # ce qui permet de cartographier les verbes de /api/v1/* sans credentials.
    # Comme l'API n'a pas besoin d'un vrai preflight CORS (aucun CORSMiddleware
    # n'est configuré), on renvoie directement un 401 générique, sans Allow.
    if request.method == "OPTIONS" and request.url.path.startswith("/api/v1/"):
        return JSONResponse(status_code=401, content={"detail": "Authentication required"})
    return await call_next(request)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    nonce = secrets.token_urlsafe(16)
    request.state.nonce = nonce
    response: Response = await call_next(request)
    # L'instance de démo ne doit pas être indexée : elle sert le même contenu que
    # le site du projet et lui prendrait ses positions. En-tête plutôt que balise
    # meta, pour couvrir aussi les réponses non-HTML.
    if settings.demo_mode:
        response.headers["X-Robots-Tag"] = "noindex, nofollow"
    if request.url.path.startswith("/static/"):
        # Asset versionné (?v=) → immuable 1 an ; sinon cache court (favicons, libs)
        if request.query_params.get("v"):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            response.headers["Cache-Control"] = "public, max-age=3600"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response
    csp = (
        "default-src 'self'; "
        # 'unsafe-eval' requis par Alpine.js (build standard, non-CSP) : son
        # évaluateur d'expressions x-data/x-text/:bind repose sur AsyncFunction.
        # Retiré par erreur le 2026-08-01, ça cassait toute la sidebar (dossiers/
        # tags/renommage inline) sans lever d'erreur visible côté serveur.
        f"script-src 'self' 'nonce-{nonce}' 'unsafe-eval'; "
        "style-src 'self' 'unsafe-inline'; "
        "font-src 'self'; "
        "img-src 'self' data:; "
        "connect-src 'self'; "
        "frame-ancestors 'none'; "
        "base-uri 'self'; "
        "form-action 'self'"
    )
    if request.url.path == "/proxy/img":
        # Contenu venu d'un tiers : même ouvert directement, il ne s'exécute pas.
        csp = "default-src 'none'; style-src 'unsafe-inline'; sandbox; frame-ancestors 'none'"
    response.headers["Content-Security-Policy"] = csp
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-XSS-Protection"] = "1; mode=block"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "geolocation=(), microphone=(), camera=()"
    return response


@app.exception_handler(NotAuthenticated)
async def not_authenticated_handler(request: Request, exc: NotAuthenticated):
    # En démo il n'y a pas d'IdP : le visiteur est envoyé sur la page qui lui
    # propose d'ouvrir un espace jetable.
    if settings.demo_mode:
        return RedirectResponse(url="/demo")
    return RedirectResponse(url="/auth/login")


_csrf = [Depends(csrf_protect)]
# Routeurs entièrement fermés en démo : l'administration, et FreshRSS qui stocke
# des identifiants et interroge une URL fournie par l'utilisateur.
_no_demo = [Depends(forbid_in_demo_dep)]

app.include_router(auth_router.router)
app.include_router(oidc_router.router)
app.include_router(demo_router.router, dependencies=_csrf)  # 404 hors mode démo
app.include_router(links_router.router, dependencies=_csrf)
app.include_router(tags_router.router, dependencies=_csrf)
app.include_router(folders_router.router, dependencies=_csrf)
app.include_router(settings_router.router, dependencies=_csrf)
app.include_router(public_router.router)  # pas de CSRF ni auth
app.include_router(lang_router.router)  # GET bénin, accessible sans auth
app.include_router(admin_router.router, dependencies=_csrf + _no_demo)
app.include_router(api_router.router)  # JSON API - pas de CSRF, auth par X-API-Key
app.include_router(freshrss_settings_router, dependencies=_csrf + _no_demo)
app.include_router(freshrss_api_router)  # JSON API FreshRSS - pas de CSRF
app.include_router(feed_import_router, dependencies=_csrf + _no_demo)  # URL fournie : fermé en démo


@app.get("/robots.txt", include_in_schema=False)
def robots():
    """Fermé aux robots sur l'instance de démo, absent partout ailleurs.

    Une instance normale héberge des pages publiques `/u/<slug>` que leur
    propriétaire veut voir indexées : ne rien servir y laisse le comportement
    par défaut (tout est autorisé), inchangé.
    """
    if not settings.demo_mode:
        raise HTTPException(status_code=404)
    return PlainTextResponse("User-agent: *\nDisallow: /\n")


@app.get("/health")
def health():
    # Pas de version/commit hash ici : endpoint public non-authentifié,
    # réservé aux sondes de liveness (Docker healthcheck, UptimeKuma).
    return {"status": "ok"}
