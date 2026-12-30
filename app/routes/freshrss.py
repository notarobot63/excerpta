import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlsplit, urlunsplit

from bs4 import BeautifulSoup
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import text
from sqlmodel import Session, select

from ..auth import get_current_user
from ..background import spawn
from ..crypto import decrypt, encrypt
from ..database import engine, get_session, release_connection
from ..models import Folder, FreshRSSConfig, Link, User
from ..ratelimit import rate_limit
from .api import _get_api_user
from .links import _assert_public_url, _safe_url, refresh_links_meta, safe_request
from .links.constants import MAX_DESC_LEN, MAX_TITLE_LEN, MAX_URL_LEN
from .links.enrichment import _parse_sem
from ..templates_cfg import templates
from ..utils import sidebar_data

logger = logging.getLogger("excerpta.freshrss")

settings_router = APIRouter()
api_router = APIRouter(prefix="/api/v1")

# Pas de client HTTP propre à ce module : tous les appels sortants passent par
# `safe_request`, qui utilise le client partagé de net_guard derrière la garde SSRF.


# ── Greader API helpers ───────────────────────────────────────────────────────

# Plafond d'articles étoilés importés en une passe (anti-DoS mémoire)
_MAX_STARRED_ITEMS = 5000
# HTML gardé par article (il ne sert qu'à la description et à la vignette), et
# pour toute la passe. Au-delà, les articles sont importés sans description.
_MAX_ITEM_HTML = 32 * 1024
_MAX_TOTAL_HTML = 20 * 1024 * 1024
_MAX_HREFS = 10
# Articles analysés entre deux passages de main aux autres analyses.
_PARSE_BATCH = 25


def _plain_text(resp) -> str:
    # Pas `resp.text` : il décode avec le codec choisi par le serveur, `punycode`
    # compris (voir net_guard._WEB_CHARSETS). Ces réponses sont en ASCII.
    return resp.content.decode("utf-8", errors="replace")


async def _greader_auth(base_url: str, user: str, token: str) -> str:
    # safe_request et non le client brut : ce dernier suit les redirections sans
    # les revalider (garde SSRF contournable), et rejouerait ces identifiants
    # vers l'hôte d'arrivée sur un 307/308. `same_host_only` ferme ce second
    # angle, ici comme sur les trois autres appels Greader.
    resp = await safe_request(
        "POST",
        f"{base_url}/api/greader.php/accounts/ClientLogin",
        same_host_only=True,
        data={"Email": user, "Passwd": token},
        timeout=10,
    )
    if resp.status_code != 200:
        raise RuntimeError(f"Auth FreshRSS échouée (HTTP {resp.status_code})")
    for line in _plain_text(resp).splitlines():
        if line.startswith("Auth="):
            return line[5:].strip()
    raise RuntimeError("FreshRSS n'a pas retourné de token Auth")


async def _greader_token(base_url: str, auth: str) -> str:
    resp = await safe_request(
        "GET",
        f"{base_url}/api/greader.php/reader/api/0/token",
        same_host_only=True,
        headers={"Authorization": f"GoogleLogin auth={auth}"},
        timeout=10,
    )
    return _plain_text(resp).strip() if resp.status_code == 200 else ""


# Désétoilages simultanés lors d'un rattrapage : borne la rafale envoyée au
# serveur FreshRSS de l'utilisateur, qui est souvent une machine modeste.
_UNSTAR_CONCURRENCY = 5


async def _edit_tag_unstar(config: "FreshRSSConfig", auth: str, t_token: str, item_id: str) -> bool:
    """Retire l'étoile d'un article, avec une session Greader déjà ouverte."""
    resp = await safe_request(
        "POST",
        f"{config.freshrss_url}/api/greader.php/reader/api/0/edit-tag",
        same_host_only=True,
        headers={"Authorization": f"GoogleLogin auth={auth}"},
        data={"i": item_id, "r": "user/-/state/com.google/starred", "T": t_token},
        timeout=10,
    )
    return resp.status_code == 200


async def unstar_items(config: "FreshRSSConfig", item_ids: list[str]) -> int:
    """Désétoile plusieurs articles en une seule session. Retourne le nombre d'échecs.

    Une authentification pour tout le lot, et non par article : `unstar_item`
    rouvrait une session complète à chaque appel, soit trois requêtes par
    article. Sur un rattrapage de cent articles, cela faisait trois cents
    requêtes là où cent-deux suffisent, toutes émises en même temps faute de
    borne sur le parallélisme.
    """
    if not item_ids:
        return 0
    try:
        auth = await _greader_auth(config.freshrss_url, config.freshrss_user, decrypt(config.freshrss_token))
        t_token = await _greader_token(config.freshrss_url, auth)
    except Exception as exc:
        logger.warning("FreshRSS unstar : session refusée pour %d articles : %s", len(item_ids), exc)
        return len(item_ids)

    semaphore = asyncio.Semaphore(_UNSTAR_CONCURRENCY)

    async def _one(item_id: str) -> bool:
        async with semaphore:
            try:
                return await _edit_tag_unstar(config, auth, t_token, item_id)
            except Exception as exc:
                logger.warning("FreshRSS unstar failed item_id=%s : %s", item_id, exc)
                return False

    resultats = await asyncio.gather(*(_one(i) for i in item_ids))
    echecs = sum(1 for ok in resultats if not ok)
    if echecs:
        logger.warning("FreshRSS unstar : %d échec(s) sur %d articles", echecs, len(item_ids))
    return echecs


async def unstar_item(config: "FreshRSSConfig", item_id: str) -> bool:
    """Déséttoile un article FreshRSS. Retourne True si succès."""
    return await unstar_items(config, [item_id]) == 0


def unstar_in_background(session: Session, user_id: int, item_ids: list) -> None:
    """Désétoile les articles de liens supprimés, sans attendre le réseau.

    À appeler après le commit, sur tous les chemins de suppression : un article
    resté étoilé est réimporté à la synchro suivante, et le lien supprimé
    réapparaît. Les valeurs vides (liens sans article FreshRSS) sont ignorées.
    """
    ids = list(dict.fromkeys(i for i in item_ids if i))
    if not ids:
        return
    config = session.exec(select(FreshRSSConfig).where(FreshRSSConfig.user_id == user_id)).first()
    if config and config.freshrss_url:
        spawn(unstar_items(_snapshot(config), ids), name=f"unstar-deleted-{user_id}")


def _compact(item: dict) -> dict:
    """L'article réduit aux champs utilisés, chacun borné. Le plafond en nombre
    ne suffisait pas : 5000 articles de taille libre épuisaient la mémoire."""
    def _hrefs(key: str) -> list[dict]:
        return [{"href": str(s.get("href") or ""), "type": str(s.get("type") or "")[:100]}
                for s in (item.get(key) or [])[:_MAX_HREFS]
                if len(str(s.get("href") or "")) <= MAX_URL_LEN]

    item_id, published = item.get("id"), item.get("published")
    return {
        "id": str(item_id) if item_id and len(str(item_id)) <= 500 else None,
        "title": str(item.get("title") or "")[:MAX_TITLE_LEN],
        "published": published if isinstance(published, (int, float)) else str(published or "")[:20],
        "canonical": _hrefs("canonical"),
        "alternate": _hrefs("alternate"),
        "enclosure": _hrefs("enclosure"),
        "summary": {"content": str((item.get("summary") or {}).get("content") or "")[:_MAX_ITEM_HTML]},
    }


def _read_page(content: bytes) -> tuple[list[dict], str | None, int]:
    """Une page d'articles : articles réduits, suite éventuelle, nombre reçu."""
    data = json.loads(content)
    batch = data.get("items") or []
    return [_compact(i) for i in batch[:_MAX_STARRED_ITEMS]], data.get("continuation"), len(batch)


async def _greader_starred(base_url: str, auth: str) -> list[dict]:
    url = (
        f"{base_url}/api/greader.php/reader/api/0/stream/contents"
        "/user/-/state/com.google/starred"
    )
    headers = {"Authorization": f"GoogleLogin auth={auth}"}
    items: list[dict] = []
    html_size = 0
    continuation: str | None = None
    while True:
        params: dict = {"output": "json", "n": 200}
        if continuation:
            params["c"] = continuation
        resp = await safe_request(
            "GET", url, same_host_only=True, headers=headers, params=params, timeout=15
        )
        if resp.status_code != 200:
            # Une liste vide ou partielle passerait pour une synchro réussie.
            raise RuntimeError(f"FreshRSS: starred items unavailable (HTTP {resp.status_code})")
        batch, continuation, received = await asyncio.to_thread(_read_page, resp.content)
        for item in batch:
            html_size += len(item["summary"]["content"])
            if html_size > _MAX_TOTAL_HTML:
                item["summary"]["content"] = ""
        items.extend(batch)
        # Plafond anti-DoS : borne l'ingestion mémoire sur un compte hostile/volumineux
        if len(items) >= _MAX_STARRED_ITEMS:
            del items[_MAX_STARRED_ITEMS:]
            break
        if not continuation or received < 200:
            break
    return items


def _extract_url(item: dict) -> str | None:
    for src in (item.get("canonical") or []) + (item.get("alternate") or []):
        href = src.get("href", "")
        # Même filtre qu'à la saisie d'un lien : pas d'hôte privé ni de schéma exotique.
        if _safe_url(href):
            return href
    return None


def _extract_thumbnail(item: dict) -> str:
    """Extrait un thumbnail depuis un item GReader (enclosure ou première <img> du summary)."""
    for enc in item.get("enclosure") or []:
        href = enc.get("href", "")
        mime = enc.get("type", "")
        if href.startswith("http") and mime.startswith("image/") and _safe_url(href):
            return href
    summary = item.get("summary") or {}
    content = summary.get("content", "")
    if content:
        soup = BeautifulSoup(content[:_MAX_ITEM_HTML], "html.parser")
        for img in soup.find_all("img", src=True):
            src = img["src"].strip()
            if src.startswith("http") and len(src) <= MAX_URL_LEN and _safe_url(src):
                return src
    return ""


def _extract_description(item: dict) -> str:
    content = (item.get("summary") or {}).get("content") or ""
    if not content:
        return ""
    return BeautifulSoup(content[:_MAX_ITEM_HTML], "html.parser").get_text(" ", strip=True)[:MAX_DESC_LEN]


def _parse_item(item: dict) -> tuple[str, str]:
    try:
        return _extract_description(item), _extract_thumbnail(item)
    except ValueError:
        # « &#999…; » trop long : l'erreur arrêtait toute la synchro du compte.
        return "", ""


async def _parse_items(items: list[dict]) -> list[tuple[str, str]]:
    """(description, vignette) de chaque article, hors de la boucle d'événements."""
    parsed: list[tuple[str, str]] = []
    for i in range(0, len(items), _PARSE_BATCH):
        batch = items[i:i + _PARSE_BATCH]
        async with _parse_sem:
            parsed += await asyncio.to_thread(
                lambda: [_parse_item(it) for it in batch])
    return parsed


# ── Sync core ─────────────────────────────────────────────────────────────────

def normalise_base_url(raw: str) -> str:
    """Normalise l'URL de base saisie : schéma et hôte en minuscules.

    Un `HTTPS://RSS.exemple.org` fonctionne — httpx et urlparse normalisent ce
    qu'ils interprètent — mais la valeur stockée sert aussi à des comparaisons
    de chaînes et s'affiche telle quelle. La casse du chemin est préservée, elle
    est significative côté serveur.
    """
    candidate = (raw or "").strip().rstrip("/")
    if not candidate:
        return ""
    parsed = urlsplit(candidate)
    if not parsed.scheme or not parsed.netloc:
        return candidate  # laissé tel quel, la garde d'URL le refusera
    # Sans query : les chemins de l'API sont ajoutés en suffixe, une query
    # laissée là donnerait à l'utilisateur la main sur l'URL réellement appelée.
    return urlunsplit((
        parsed.scheme.lower(), parsed.netloc.lower(), parsed.path, "", ""
    ))


def freshrss_folder(session: Session, config: FreshRSSConfig) -> Optional[Folder]:
    """Dossier où la synchro range les articles étoilés, ou None.

    Suivi par `config.folder_id` : l'utilisateur peut renommer ou déplacer le
    dossier sans que la synchro le perde. Le repli par nom ne sert qu'aux
    configurations antérieures à cette colonne ; `sync_user` enregistre alors
    l'identifiant trouvé.
    """
    if config.folder_id is not None:
        folder = session.get(Folder, config.folder_id)
        if folder and folder.user_id == config.user_id:
            return folder
    return session.exec(
        select(Folder).where(
            Folder.user_id == config.user_id,
            Folder.name == config.group_name,
        )
    ).first()


def forget_freshrss_folder(session: Session, user_id: int, folder_ids: Optional[set] = None) -> None:
    """Oublie le dossier suivi quand il est supprimé (tous si `folder_ids` est None).

    SQLite peut réattribuer l'identifiant d'un dossier supprimé : laissé en
    place, il désignerait un jour un dossier sans rapport, dont la synchro
    désétoilerait alors le contenu importé.
    """
    config = session.exec(
        select(FreshRSSConfig).where(FreshRSSConfig.user_id == user_id)
    ).first()
    if config and config.folder_id is not None and (
        folder_ids is None or config.folder_id in folder_ids
    ):
        config.folder_id = None
        session.add(config)


async def _assert_safe_freshrss_url(url: str) -> None:
    if not await _assert_public_url(url):
        raise ValueError("URL FreshRSS invalide ou pointant vers une adresse privée")


# Une synchro à la fois par utilisateur. La boucle périodique, « Synchroniser
# maintenant » et l'API peuvent se chevaucher, et sync_user attend le réseau
# (désétoilage) entre la lecture des URL existantes et l'insertion des
# nouvelles : deux passes simultanées inséraient les mêmes liens en double.
_sync_locks: dict[int, asyncio.Lock] = {}
# Un serveur FreshRSS lent ne doit pas bloquer la synchro des autres comptes.
_SYNC_USER_DEADLINE = 300


def sync_error_message(exc: Exception) -> str:
    """Message présentable d'un échec de synchro. Les RuntimeError sont les
    nôtres et disent ce qui ne va pas ; le reste (réseau, JSON, redirection
    refusée) est journalisé en détail et résumé."""
    if isinstance(exc, RuntimeError):
        return str(exc)
    return f"FreshRSS unreachable or invalid response ({type(exc).__name__})"


async def sync_user(config: FreshRSSConfig, session: Session) -> int:
    """Sync les étoilés FreshRSS d'un utilisateur. Retourne le nombre de liens ajoutés."""
    lock = _sync_locks.setdefault(config.user_id, asyncio.Lock())
    # Ni l'attente du verrou ni celle du serveur ne gardent de connexion : une
    # quinzaine de synchros en attente épuisaient le pool et gelaient l'application.
    release_connection(session)
    async with lock, asyncio.timeout(_SYNC_USER_DEADLINE):
        return await _sync_user(config, session)


def _snapshot(config: FreshRSSConfig) -> FreshRSSConfig:
    """Copie hors session, lisible pendant une attente réseau."""
    return FreshRSSConfig(id=config.id, user_id=config.user_id, freshrss_url=config.freshrss_url,
                          freshrss_user=config.freshrss_user, freshrss_token=config.freshrss_token)


def _reload(config_id: int, before: FreshRSSConfig, session: Session) -> FreshRSSConfig:
    """La configuration après l'attente, si c'est encore la même. Compte supprimé,
    identifiant réattribué ou serveur changé : ne rien écrire."""
    config = session.get(FreshRSSConfig, config_id, populate_existing=True)
    if not config or (config.user_id, config.freshrss_url) != (before.user_id, before.freshrss_url):
        raise RuntimeError("FreshRSS settings changed during the sync")
    return config


async def _sync_user(config: FreshRSSConfig, session: Session) -> int:
    session.refresh(config)  # une passe concurrente a pu écrire pendant l'attente du verrou
    source = _snapshot(config)
    release_connection(session)
    try:
        await _assert_safe_freshrss_url(source.freshrss_url)
    except ValueError as exc:
        raise RuntimeError(str(exc))
    auth = await _greader_auth(source.freshrss_url, source.freshrss_user, decrypt(source.freshrss_token))
    items = await _greader_starred(source.freshrss_url, auth)

    by_url: dict[str, dict] = {}
    for item in items:
        url = _extract_url(item)
        if url:
            by_url.setdefault(url, item)
    candidate_urls = list(by_url)
    known: set = set()
    if candidate_urls:
        known = set(session.exec(
            select(Link.url).where(Link.user_id == source.user_id, Link.url.in_(candidate_urls))).all())
        release_connection(session)
    fresh_urls = [u for u in candidate_urls if u not in known]
    parsed = dict(zip(fresh_urls, await _parse_items([by_url[u] for u in fresh_urls])))

    # Plus aucune attente d'ici au commit.
    config = _reload(source.id, source, session)
    if not candidate_urls:
        # Rien d'étoilé : la synchro a bien eu lieu. Sorti avant la création du
        # dossier, pour ne pas en recréer un vide à qui vient de le supprimer.
        config.last_sync = datetime.now(timezone.utc).replace(tzinfo=None)
        session.add(config)
        session.commit()
        return 0

    folder = freshrss_folder(session, config)
    if not folder:
        folder = Folder(user_id=config.user_id, name=config.group_name)
        session.add(folder)
        session.flush()
    if config.folder_id != folder.id:
        config.folder_id = folder.id
        session.add(config)

    params: dict = {"uid": config.user_id}
    for i, u in enumerate(candidate_urls):
        params[f"u{i}"] = u
    placeholders = ", ".join(f":u{i}" for i in range(len(candidate_urls)))
    existing_rows = session.execute(
        text(f"SELECT id, url, freshrss_item_id, folder_id FROM links WHERE user_id = :uid AND url IN ({placeholders})"),
        params,
    ).fetchall()
    existing_urls = {row[1] for row in existing_rows}
    url_to_item_id = {u: i.get("id") for u, i in by_url.items() if i.get("id")}
    # Self-healing : un lien importé depuis FreshRSS, encore étoilé mais sorti
    # du dossier, doit être désétoilé (rattrape les désétoilages au
    # déplacement qui auraient échoué). Tous les existing_rows correspondent
    # à des items actuellement étoilés (URLs issues de items).
    #
    # « Importé » = porte déjà un freshrss_item_id. Un lien enregistré à la
    # main ailleurs, puis étoilé dans FreshRSS, n'en a pas : il n'a jamais
    # quitté le dossier, et le désétoiler effaçait l'étoile que l'utilisateur
    # venait de poser.
    orphan_item_ids: list[str] = []
    for link_id, url, current_item_id, link_folder_id in existing_rows:
        if link_folder_id == folder.id:
            # Backfill : liens importés avant la colonne freshrss_item_id. Seuls
            # ceux du dossier sont des imports ; en marquer d'autres les
            # ferait désétoiler à la synchro suivante.
            if current_item_id is None and url in url_to_item_id:
                session.execute(
                    text("UPDATE links SET freshrss_item_id = :iid WHERE id = :lid"),
                    {"iid": url_to_item_id[url], "lid": link_id},
                )
        elif current_item_id:
            orphan_item_ids.append(current_item_id)

    new_links: list[Link] = []
    for url, item in by_url.items():
        # Absent de `parsed` : lien supprimé pendant l'analyse, repris au passage suivant.
        if url in existing_urls or url not in parsed:
            continue

        title = (item.get("title") or "").strip() or url
        description, thumbnail = parsed[url]

        pub_ts = item.get("published")
        try:
            created = datetime.fromtimestamp(int(pub_ts), tz=timezone.utc).replace(tzinfo=None) if pub_ts else None
        except (ValueError, TypeError, OverflowError, OSError):
            created = None

        link = Link(
            user_id=config.user_id,
            url=url,
            title=title[:500],
            description=description,
            note="",
            favicon_url="",
            thumbnail_url=thumbnail,
            folder_id=folder.id,
            freshrss_item_id=item.get("id") or None,
            **({"created_at": created, "updated_at": created} if created else {}),
        )
        session.add(link)
        new_links.append(link)
        existing_urls.add(url)

    if new_links:
        # Un seul flush pour assigner tous les IDs. L'index FTS est alimenté
        # par le déclencheur `links_ai` (ces liens n'ont pas d'étiquette).
        session.flush()

    config.last_sync = datetime.now(timezone.utc).replace(tzinfo=None)
    config.synced_count += len(new_links)
    session.add(config)
    to_refresh = [(link.id, link.url) for link in new_links]
    session.commit()

    if to_refresh:
        spawn(refresh_links_meta(to_refresh), name="freshrss-refresh")
    if orphan_item_ids:
        # Après le commit : ni connexion ni verrou d'écriture SQLite pendant ces
        # requêtes, qui faisaient échouer les autres écritures (« database is locked »).
        await unstar_items(source, orphan_item_ids)

    return len(to_refresh)


async def sync_all_enabled() -> None:
    """Parcourt tous les utilisateurs FreshRSS actifs et les synchronise."""
    with Session(engine) as session:
        configs = list(
            session.exec(
                select(FreshRSSConfig)
                .join(User, User.id == FreshRSSConfig.user_id)
                .where(FreshRSSConfig.is_enabled == True, User.is_active == True)  # noqa: E712
            ).all()
        )
    for cfg in configs:
        try:
            with Session(engine) as session:
                fresh = session.get(FreshRSSConfig, cfg.id)
                owner = session.get(User, fresh.user_id) if fresh else None
                # Revérifié ici : le compte a pu être désactivé depuis la liste.
                if not fresh or not fresh.is_enabled or not owner or not owner.is_active:
                    continue
                added = await sync_user(fresh, session)
                logger.info("FreshRSS sync user_id=%d : +%d liens", cfg.user_id, added)
        except TimeoutError:
            logger.warning("FreshRSS sync timeout user_id=%d", cfg.user_id)
        except Exception as exc:
            logger.error("FreshRSS sync error user_id=%d : %s", cfg.user_id, exc)


# ── API endpoint (pour cron ou appel externe) ─────────────────────────────────

@api_router.post("/freshrss/sync", dependencies=[Depends(rate_limit(10, 60))])
async def api_freshrss_sync(
    user: User = Depends(_get_api_user),
    session: Session = Depends(get_session, scope="function"),
):
    config = session.exec(
        select(FreshRSSConfig).where(FreshRSSConfig.user_id == user.id)
    ).first()
    if not config or not config.is_enabled:
        raise HTTPException(
            status_code=404,
            detail="No active FreshRSS configuration for this user",
        )
    user_id = user.id
    try:
        added = await sync_user(config, session)
    except Exception as exc:
        logger.warning("FreshRSS sync (API) failed user_id=%d", user_id, exc_info=True)
        raise HTTPException(status_code=502, detail=sync_error_message(exc))
    return {
        "added": added,
        "total": config.synced_count,
        "last_sync": config.last_sync.isoformat() if config.last_sync else None,
    }


# ── Page de configuration ─────────────────────────────────────────────────────

@settings_router.get("/settings/freshrss", response_class=HTMLResponse)
async def freshrss_settings_form(
    request: Request,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session, scope="function"),
):
    config = session.exec(
        select(FreshRSSConfig).where(FreshRSSConfig.user_id == current_user.id)
    ).first()
    return templates.TemplateResponse(
        request,
        "settings/freshrss.html",
        {
            "user": current_user,
            "config": config,
            **sidebar_data(session, current_user.id),
        },
    )


def _origin(url: str) -> tuple:
    parsed = urlsplit(url)
    try:
        port = parsed.port
    except ValueError:
        port = None
    return parsed.scheme, parsed.hostname, port or {"http": 80, "https": 443}.get(parsed.scheme)


@settings_router.post("/settings/freshrss", dependencies=[Depends(rate_limit(30, 3600))])
async def freshrss_settings_save(
    request: Request,
    freshrss_url: str = Form(""),
    freshrss_user: str = Form(""),
    freshrss_token: str = Form(""),
    group_name: str = Form("FreshRSS"),
    is_enabled: Optional[str] = Form(default=None),
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session, scope="function"),
):
    user_id = current_user.id
    release_connection(session)  # la résolution DNS peut durer
    url = normalise_base_url(freshrss_url[:MAX_URL_LEN])
    if url:
        try:
            await _assert_safe_freshrss_url(url)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid FreshRSS URL or private address")

    config = session.exec(
        select(FreshRSSConfig).where(FreshRSSConfig.user_id == user_id)
    ).first()
    if not config:
        config = FreshRSSConfig(user_id=user_id)

    if config.freshrss_token and not freshrss_token.strip() and _origin(url) != _origin(config.freshrss_url):
        # Le mot de passe a été saisi pour l'ancien serveur : jamais envoyé au nouveau.
        if url:
            return RedirectResponse(url="/settings/freshrss?token_needed=1", status_code=303)
        config.freshrss_token = ""

    config.freshrss_url = url
    config.freshrss_user = freshrss_user.strip()[:200]
    if freshrss_token.strip():  # ne pas écraser avec vide si champ laissé vide
        config.freshrss_token = encrypt(freshrss_token.strip()[:500])
    new_group_name = group_name.strip()[:200] or "FreshRSS"
    if config.id is not None and new_group_name != config.group_name:
        # Changer le nom renomme le dossier existant plutôt que d'en faire
        # créer un autre : la synchro suivante aurait désétoilé tout ce qui
        # restait dans l'ancien.
        folder = freshrss_folder(session, config)
        if folder:
            folder.name = new_group_name
            config.folder_id = folder.id
            session.add(folder)
    config.group_name = new_group_name
    config.is_enabled = is_enabled is not None
    session.add(config)
    session.commit()
    return RedirectResponse(url="/settings/freshrss?saved=1", status_code=303)


@settings_router.post("/settings/freshrss/sync-now",
                       dependencies=[Depends(rate_limit(3, 3600))])
async def freshrss_sync_now(
    request: Request,
    current_user: User = Depends(get_current_user),
    session: Session = Depends(get_session, scope="function"),
):
    config = session.exec(
        select(FreshRSSConfig).where(FreshRSSConfig.user_id == current_user.id)
    ).first()
    if not config or not config.freshrss_url:
        raise HTTPException(status_code=400, detail="Missing FreshRSS configuration")
    user_id = current_user.id
    try:
        added = await sync_user(config, session)
    except Exception as exc:
        # Seules les RuntimeError étaient attrapées : une panne réseau ou une
        # réponse illisible finissait en erreur 500.
        logger.warning("FreshRSS sync failed user_id=%d", user_id, exc_info=True)
        raise HTTPException(status_code=502, detail=sync_error_message(exc))
    return RedirectResponse(url=f"/settings/freshrss?synced={added}", status_code=303)
