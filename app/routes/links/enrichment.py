"""Scraping des métadonnées d'une URL (titre, description, favicon, vignette)
et mise à jour asynchrone d'un lien nouvellement créé."""
import asyncio
import logging
import re
from urllib.parse import urlencode, urljoin, urlparse, urlsplit

from bs4 import BeautifulSoup
from sqlmodel import Session

from ...database import engine as db_engine
from ...models import Link
from .constants import MAX_DESC_LEN, MAX_TITLE_LEN
from .net_guard import (_MAX_HTML_BYTES, _TooLarge, _assert_public_url, _read_limited, _safe_stream,
                        _safe_url, decode_html, safe_request)

logger = logging.getLogger("excerpta.links.enrichment")

# Le <head> et les premiers paragraphes tiennent largement dans ce préfixe.
_META_PARSE_BYTES = 512 * 1024
# Borne les threads d'analyse simultanés (le GIL les sérialise de toute façon).
_parse_sem = asyncio.Semaphore(2)


_REDDIT_HOSTS = {"reddit.com", "www.reddit.com", "old.reddit.com", "new.reddit.com", "np.reddit.com", "redd.it"}
_REDDIT_HEADERS = {"User-Agent": "Excerpta/1.0 (link preview)"}


async def _reddit_meta(url: str) -> dict | None:
    """Titre d'un post Reddit par son oEmbed public.

    Reddit sert à un serveur une page « Please wait for verification » au
    lieu du post : le titre enregistré devenait « Reddit ». Les liens de
    partage (/r/<sub>/s/<code>, redd.it) sont d'abord résolus par leur
    redirection. None : laisser le scraping générique essayer.
    """
    try:
        path = urlsplit(url).path
        if "/s/" in path or urlsplit(url).hostname == "redd.it":
            path = urlsplit(str((await safe_request("HEAD", url, headers=_REDDIT_HEADERS)).url)).path
        if "/comments/" not in path:
            return None  # oEmbed ne couvre que les posts et commentaires
        post = "https://www.reddit.com" + path
        resp = await safe_request("GET", "https://www.reddit.com/oembed?" + urlencode({"url": post}),
                                  headers=_REDDIT_HEADERS)
        data = resp.json() if resp.status_code == 200 else {}
    except Exception:
        logger.warning("Reddit oEmbed failed for %s", url, exc_info=True)
        return None
    title = (data.get("title") or "").strip()
    if not title:
        return None
    sub = re.search(r"/r/([^/]+)", path)
    author = data.get("author_name") or ""
    return {
        "title": title,
        "description": " · ".join(p for p in (f"r/{sub.group(1)}" if sub else "", f"u/{author}" if author else "") if p),
        "favicon_url": "https://www.reddit.com/favicon.ico",
        "thumbnail_url": "",
    }


async def _fetch_meta(url: str) -> dict:
    if not _safe_url(url):
        return {"title": "", "description": "", "favicon_url": ""}
    if urlsplit(url).hostname in _REDDIT_HOSTS:
        meta = await _reddit_meta(url)
        if meta:
            return meta
    if not await _assert_public_url(url):
        return {"title": "", "description": "", "favicon_url": ""}
    try:
        async with _safe_stream("GET", url, headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:128.0) Gecko/20100101 Firefox/128.0",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "fr,fr-FR;q=0.8,en-US;q=0.5,en;q=0.3",
        }, timeout=5) as resp:
            if resp.status_code >= 400:
                return {"title": "", "description": "", "favicon_url": ""}
            final_url = str(resp.url)
            try:
                body = await _read_limited(resp, _MAX_HTML_BYTES)
            except _TooLarge:
                return {"title": "", "description": "", "favicon_url": ""}
        html = decode_html(resp, body[:_META_PARSE_BYTES])
        # Hors de la boucle d'événements : bs4 sur 5 Mio la bloquait ~25 s pour
        # toute l'instance (audit 11-06, constat 2).
        async with _parse_sem:
            return await asyncio.to_thread(_parse_meta, html, final_url)
    except Exception:
        logger.warning("Échec de récupération des métadonnées pour %s", url, exc_info=True)
        return {"title": "", "description": "", "favicon_url": ""}


def _parse_meta(html: str, final_url: str) -> dict:
    parsed = urlparse(final_url)
    soup = BeautifulSoup(html, "html.parser")
    title = soup.find("title")
    desc = soup.find("meta", attrs={"property": "og:description"}) or soup.find(
        "meta", attrs={"name": "description"}
    )
    description_text = desc.get("content", "").strip() if desc else ""
    if not description_text:
        # Bornes : des milliers de <p> imbriqués faisaient relire tout le document à chacun.
        for p in soup.find_all("p", limit=50):
            parts, size = [], 0
            for part in p.stripped_strings:
                parts.append(part[:400])
                size += len(parts[-1])
                if size > 400:
                    break
            text = " ".join(parts)
            if len(text) > 80:
                description_text = text[:400]
                break
    icon = soup.find("link", rel=lambda r: r and "icon" in r)
    favicon = ""
    if icon and icon.get("href"):
        # urljoin résout toutes les formes relatives contre la page finale.
        # L'ancienne concaténation collait `assets/fav.png` à l'hôte :
        # « https://example.comassets/fav.png », soit un autre hôte.
        href = urljoin(final_url, icon["href"].strip())
        if _safe_url(href):  # schéma http(s) et IP publique uniquement
            favicon = href
    if not favicon:
        candidate = f"{parsed.scheme}://{parsed.netloc}/favicon.ico"
        if _safe_url(candidate):
            favicon = candidate
    og_img = soup.find("meta", attrs={"property": "og:image"}) or \
             soup.find("meta", attrs={"name": "twitter:image"})
    thumbnail = ""
    if og_img:
        raw = og_img.get("content", "").strip()
        raw = urljoin(final_url, raw) if raw else ""
        if _safe_url(raw):
            thumbnail = raw
    if not thumbnail:
        content_zone = soup.find(["article", "main"]) or soup
        for img in content_zone.find_all("img"):
            raw = (
                img.get("src", "")
                or img.get("data-src", "")
                or img.get("data-lazy-src", "")
                or img.get("data-original", "")
            ).strip()
            if not raw or raw.startswith("data:"):
                continue
            if raw.lower().endswith(".svg"):
                continue
            try:
                w = int(img.get("width") or 0)
                h = int(img.get("height") or 0)
                if (w and w < 100) or (h and h < 100):
                    continue
            except ValueError:
                pass
            raw = urljoin(final_url, raw)
            if _safe_url(raw):
                thumbnail = raw
                break
    return {
        "title": title.text.strip() if title else "",
        "description": description_text,
        "favicon_url": favicon,
        "thumbnail_url": thumbnail,
    }


async def _fetch_and_update_meta(link_id: int, url: str) -> bool:
    """Récupère les métadonnées et complète les champs vides du lien.

    Seul chemin d'enrichissement : création, import, synchro FreshRSS et
    rafraîchissement en masse passent tous par ici. Quatre copies de ce bloc
    avaient divergé, et trois d'entre elles stockaient `og:description` sans
    plafond. L'index FTS suit par le déclencheur `links_au`.
    Retourne True si le lien a été modifié.
    """
    meta = await _fetch_meta(url)
    with Session(db_engine) as s:
        link = s.get(Link, link_id)
        # L'URL est revérifiée : l'id a pu être réattribué au lien d'un autre
        # utilisateur pendant le fetch (audit 11-06, constat 6).
        if not link or link.url != url:
            return False
        changed = False
        if (not link.title or link.title == url) and meta.get("title"):
            link.title = meta["title"][:MAX_TITLE_LEN]
            changed = True
        if not link.description and meta.get("description"):
            link.description = meta["description"][:MAX_DESC_LEN]
            changed = True
        if not link.favicon_url and meta.get("favicon_url"):
            link.favicon_url = meta["favicon_url"]
            changed = True
        if not link.thumbnail_url and meta.get("thumbnail_url"):
            link.thumbnail_url = meta["thumbnail_url"]
            changed = True
        if changed:
            s.add(link)
            s.commit()
        return changed


async def refresh_links_meta(links: list[tuple[int, str]]) -> None:
    """Enrichit une série de liens `(id, url)` l'un après l'autre, en tâche de fond.

    Un échec ne doit pas interrompre la série, mais il est journalisé : les
    anciennes boucles l'avalaient sans trace.
    """
    for link_id, url in links:
        try:
            await _fetch_and_update_meta(link_id, url)
        except Exception:
            logger.warning("Enrichissement du lien %s en échec", link_id, exc_info=True)
