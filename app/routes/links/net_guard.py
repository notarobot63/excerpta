"""Garde SSRF unique + client HTTP partagé, utilisés par tout le package `links`.

Extrait tel quel de l'ancien `app/routes/links.py` (aucun changement de
comportement) : `_assert_public_url` doit être appelé avant toute requête
sortante, `_safe_stream` revalide chaque saut de redirection.
"""
import asyncio
import codecs
import ipaddress
import logging
import re
import socket
import time
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from http.cookiejar import CookieJar, DefaultCookiePolicy
from urllib.parse import urlparse

import httpcore
import httpx

from .constants import MAX_URL_LEN

logger = logging.getLogger("excerpta.links.net_guard")

_http_client: httpx.AsyncClient | None = None


def set_http_client(client: httpx.AsyncClient) -> None:
    global _http_client
    _http_client = client


def no_cookies() -> CookieJar:
    """Pot qui refuse tout, pour le client partagé par tous les comptes.

    Celui de httpx gardait les cookies de chaque site visité et les renvoyait
    aux requêtes des autres comptes (audit 12-30)."""
    return CookieJar(policy=DefaultCookiePolicy(allowed_domains=[]))


def _with_cookies(kwargs: dict, jar: httpx.Cookies, url: str) -> dict:
    probe = httpx.Request("GET", url)
    jar.set_cookie_header(probe)
    if "cookie" not in probe.headers:
        return kwargs
    return {**kwargs, "headers": {**(kwargs.get("headers") or {}), "Cookie": probe.headers["cookie"]}}


# Plafonds de téléchargement (anti-DoS mémoire)
_MAX_HTML_BYTES = 5 * 1024 * 1024   # 5 Mo pour le HTML d'une page (extraction meta / reader)
_MAX_API_BYTES = 10 * 1024 * 1024   # 10 Mo pour une réponse d'API JSON (page d'articles FreshRSS)
_MAX_REDIRECTS = 5
# Délai total de lecture d'un corps : le timeout httpx est par opération, un
# serveur qui distille un octet par seconde tiendrait sinon la requête indéfiniment.
_READ_DEADLINE = 30
# Durée totale d'une requête, redirections comprises : le délai d'httpx repart à
# chaque octet reçu, un serveur qui les distille gardait donc sa connexion.
_TOTAL_DEADLINE = 90


class _TooLarge(Exception):
    pass


class _UnsafeRedirect(Exception):
    """Redirection vers une cible que la garde SSRF refuse."""


class _BoundedInflate:
    """Décompression gzip ou deflate qui s'arrête à la limite demandée.

    httpx décompresse chaque bloc reçu en entier avant de le rendre, et empile
    autant de couches que l'en-tête en annonce : 492 octets en donnaient 200 Mio
    avant que la taille ne soit regardée (audit 12-30).
    """

    def __init__(self, encoding: str):
        self._raw_fallback = encoding == "deflate"
        self._inflate = zlib.decompressobj(zlib.MAX_WBITS | 16 if encoding == "gzip" else zlib.MAX_WBITS)

    def decode(self, data: bytes, limit: int) -> bytes:
        try:
            out = self._inflate.decompress(data, limit)
        except zlib.error as exc:
            if not self._raw_fallback:
                raise httpx.DecodingError(str(exc)) from exc
            # Certains serveurs envoient du deflate sans l'enveloppe zlib.
            self._raw_fallback = False
            self._inflate = zlib.decompressobj(-zlib.MAX_WBITS)
            return self.decode(data, limit)
        if data:
            self._raw_fallback = False
        return out


def _content_decoder(resp: httpx.Response) -> _BoundedInflate | None:
    # Un encodage inconnu est laissé tel quel, comme le fait httpx.
    encodings = [e.strip().lower() for e in resp.headers.get("content-encoding", "").split(",")]
    encodings = [e for e in encodings if e in ("gzip", "deflate")]
    if len(encodings) > 1:
        raise httpx.DecodingError("Stacked content encodings refused")
    return _BoundedInflate(encodings[0]) if encodings else None


async def _read_limited(resp: httpx.Response, max_bytes: int, deadline: float = _READ_DEADLINE) -> bytes:
    """Lit le corps d'une réponse httpx en streaming, en coupant à max_bytes.

    Rejette tôt via Content-Length si annoncé, sinon borne pendant la lecture.
    Un corps qui dépasse `deadline` secondes est traité comme trop gros.
    La décompression se fait ici, bornée elle aussi à max_bytes.
    L'appelant doit avoir ouvert resp via client.stream(...).
    """
    cl = resp.headers.get("content-length")
    if cl is not None:
        try:
            if int(cl) > max_bytes:
                raise _TooLarge()
        except ValueError:
            pass
    chunks: list[bytes] = []
    total = 0
    end = asyncio.get_running_loop().time() + deadline
    if resp.is_stream_consumed:
        # Corps déjà en mémoire et décodé (réponses construites par les tests).
        decoder, stream = None, resp.aiter_bytes()
    else:
        decoder, stream = _content_decoder(resp), resp.aiter_raw()
    async for chunk in stream:
        if decoder:
            chunk = decoder.decode(chunk, max_bytes - total + 1)
        total += len(chunk)
        if total > max_bytes or asyncio.get_running_loop().time() > end:
            raise _TooLarge()
        chunks.append(chunk)
    return b"".join(chunks)


# Encodages du web, et eux seuls. Python en connaît d'autres, que la page pouvait
# choisir : `punycode` se décode en temps quadratique (13 s pour 256 Kio) et
# gelait toute l'application (audit 12-30).
_WEB_CHARSETS = frozenset(codecs.lookup(name).name for name in (
    "utf-8", "ascii", "cp1250", "cp1251", "cp1252", "cp1253", "cp1254", "cp1255", "cp1256", "cp1257",
    "cp1258", "cp866", "cp874", "koi8-r", "koi8-u", "mac-roman", "mac-cyrillic",
    *(f"iso8859-{n}" for n in (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 13, 14, 15, 16)),
    "shift_jis", "cp932", "euc_jp", "iso2022_jp", "euc_kr", "cp949", "gb2312", "gbk", "gb18030", "big5", "big5hkscs",
    "utf-16", "utf-16-le", "utf-16-be",
))
_CHARSET_NAME_RE = re.compile(r"[A-Za-z0-9_:.\-]{1,40}")
# Où chercher la déclaration : la norme HTML s'arrête à 1024 octets, on tolère plus.
_CHARSET_WINDOW = 8192
# Deux expressions linéaires. Celle de bs4 (UnicodeDammit) est cubique : plusieurs
# minutes de calcul sur une page piégée, GIL tenu, donc même dans un thread.
_META_TAG_RE = re.compile(rb"<meta\b([^>]{0,1024})", re.I)
_META_CHARSET_RE = re.compile(rb"charset\s{0,8}=\s{0,8}[\"']?\s{0,8}([A-Za-z0-9_:.\-]{1,40})", re.I)
_XML_ENCODING_RE = re.compile(rb"\s{0,64}<\?xml\b[^>]{0,200}?\bencoding\s{0,8}=\s{0,8}[\"']([A-Za-z0-9_:.\-]{1,40})", re.I)
_BOMS = ((codecs.BOM_UTF8, "utf-8-sig"), (codecs.BOM_UTF16_LE, "utf-16"), (codecs.BOM_UTF16_BE, "utf-16"))


def _web_charset(name: str | None) -> str | None:
    """Codec Python du nom déclaré, ou None s'il n'est pas un encodage du web."""
    if not name or not _CHARSET_NAME_RE.fullmatch(name):
        return None
    try:
        codec = codecs.lookup(name).name
    except LookupError:
        return None
    return codec if codec in _WEB_CHARSETS else None


def _declared_charset(body: bytes) -> str | None:
    """Encodage déclaré dans le document lui-même (`<?xml ?>` ou `<meta>`)."""
    head = body[:_CHARSET_WINDOW]
    declared = _XML_ENCODING_RE.match(head)
    if not declared:
        for tag in _META_TAG_RE.finditer(head):
            declared = _META_CHARSET_RE.search(tag.group(1))
            if declared:
                break
    charset = _web_charset(declared.group(1).decode("ascii")) if declared else None
    # Une déclaration lisible en ASCII n'est pas en UTF-16 : la norme lit UTF-8.
    return "utf-8" if charset and charset.startswith("utf-16") else charset


def decode_html(resp: httpx.Response, body: bytes) -> str:
    """Décode une page HTML selon l'en-tête, sinon selon son `<meta charset>`.

    `resp.encoding` vaut `utf-8` dès que Content-Type n'a pas de charset : une
    page qui ne déclarait le sien (iso-8859-1, windows-1252) que dans le HTML
    donnait des titres en « Caf� ». Sans déclaration : UTF-8 si le corps en
    est, windows-1252 sinon.
    """
    charset = _web_charset(resp.charset_encoding)
    if charset:
        return body.decode(charset, errors="replace")
    for bom, codec in _BOMS:
        if body.startswith(bom):
            return body.decode(codec, errors="replace")
    declared = _declared_charset(body)
    for codec in (declared, "utf-8"):
        if codec:
            try:
                # Incrémental : le corps est parfois un préfixe, coupé au milieu
                # d'un caractère. Ce reste ne doit pas faire rejeter l'encodage.
                return codecs.getincrementaldecoder(codec)("strict").decode(body)
            except UnicodeDecodeError:
                pass
    return body.decode(declared or "cp1252", errors="replace")


_DNS_CACHE_TTL = 600
# Attente avant l'unique réessai sur panne temporaire du résolveur.
_DNS_RETRY_DELAY = 2.0
_dns_cache: dict[str, tuple[float, bool]] = {}
# Plafond d'entrées : chaque domaine rencontré (articles FreshRSS, vignettes,
# vérification des liens) y restait pour toujours, le TTL n'étant contrôlé
# qu'à la lecture.
_DNS_CACHE_MAX = 4096


def _dns_cache_store(hostname: str, expiry: float, result: bool, now: float) -> None:
    if hostname not in _dns_cache and len(_dns_cache) >= _DNS_CACHE_MAX:
        for key in [k for k, (exp, _) in _dns_cache.items() if exp <= now]:
            del _dns_cache[key]
        # Encore plein : on évince les plus anciennes insertions.
        while len(_dns_cache) >= _DNS_CACHE_MAX:
            del _dns_cache[next(iter(_dns_cache))]
    _dns_cache[hostname] = (expiry, result)


_DNS_TIMEOUT = 10.0
# Threads réservés au DNS : le délai libère l'appelant, pas le thread, et des noms
# lents occupaient l'exécuteur commun, dont dépend toute l'analyse des pages.
_dns_executor = ThreadPoolExecutor(max_workers=32, thread_name_prefix="dns")


async def _getaddrinfo(hostname: str):
    loop = asyncio.get_running_loop()
    # Une zone DNS lente ne doit pas faire attendre l'appelant indéfiniment.
    # TimeoutError hérite d'OSError : les appelants la traitent déjà comme un échec.
    return await asyncio.wait_for(
        loop.run_in_executor(_dns_executor, socket.getaddrinfo, hostname, None), _DNS_TIMEOUT)

_PRIVATE_NETS = [
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("0.0.0.0/8"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
]


def _is_private_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Vraie/fausse pour une IP déjà parsée, en dépliant les formes IPv4-mapped.

    `::ffff:127.0.0.1` est une adresse IPv6 qui désigne 127.0.0.1 : elle
    n'appartient à aucun réseau IPv4 de _PRIVATE_NETS, d'où la nécessité de la
    replier sur son IPv4 avant comparaison.
    """
    if isinstance(ip, ipaddress.IPv6Address):
        mapped = ip.ipv4_mapped or getattr(ip, "sixtofour", None)
        if mapped is not None:
            ip = mapped
    if any(ip in net for net in _PRIVATE_NETS):
        return True
    # Filet de sécurité pour tout ce que _PRIVATE_NETS n'énumère pas
    # (multicast, réservé, documentation, 198.18.0.0/15 bench, etc.).
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def _is_private_host(host: str) -> bool:
    if not host:
        return True
    if host.lower() in ("localhost", "local", "broadcasthost", "0.0.0.0"):
        return True
    try:
        return _is_private_ip(ipaddress.ip_address(host.strip("[]")))
    except ValueError:
        return False  # hostname DNS valide - autorisé


class _PinnedBackend(httpcore.AsyncNetworkBackend):
    """Résout une seule fois, refuse toute adresse privée et se connecte à l'IP
    validée, avant qu'un octet de la requête parte (DNS rebinding, audit 11-06,
    constat 7). Le TLS garde le nom d'hôte : httpcore passe l'origine en SNI."""

    def __init__(self) -> None:
        self._inner = httpcore.AnyIOBackend()

    async def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        try:
            infos = await _getaddrinfo(host)
        except OSError as exc:
            raise httpcore.ConnectError(str(exc)) from exc
        ips = [ipaddress.ip_address(str(i[4][0]).split("%")[0]) for i in infos]
        if not ips or any(_is_private_ip(ip) for ip in ips):
            raise httpcore.ConnectError(f"connexion refusée : {host} résout vers une adresse privée")
        # Chaque adresse a sa chance (IPv6 annoncée mais sans route, serveur du
        # lot en panne), le délai restant étant partagé entre celles à essayer.
        addresses = list(dict.fromkeys(str(ip) for ip in ips))
        deadline = None if timeout is None else time.monotonic() + timeout
        for left in range(len(addresses), 0, -1):
            share = None if deadline is None else max(deadline - time.monotonic(), 0.1) / left
            try:
                return await self._inner.connect_tcp(
                    addresses[-left], port, timeout=share,
                    local_address=local_address, socket_options=socket_options)
            except (httpcore.ConnectError, httpcore.ConnectTimeout):
                if left == 1:
                    raise

    async def connect_unix_socket(self, *args, **kwargs):
        raise httpcore.ConnectError("socket unix refusé")

    async def sleep(self, seconds: float) -> None:
        await self._inner.sleep(seconds)


def guarded_transport(**kwargs) -> httpx.AsyncHTTPTransport:
    """Transport httpx dont chaque connexion passe par `_PinnedBackend`."""
    transport = httpx.AsyncHTTPTransport(**kwargs)
    # shortcut: httpx 0.28 n'expose pas network_backend ; attribut privé de
    # httpcore 1.0, couvert par un test qui cassera à la montée de version.
    transport._pool._network_backend = _PinnedBackend()
    return transport


def _assert_peer_public(resp: httpx.Response, url: str) -> None:
    """Refuse une réponse dont le pair est une adresse privée.

    Contrôle indispensable en plus de `_hostname_resolves_public` : entre notre
    résolution et celle qu'httpx fait pour se connecter, un DNS hostile à TTL
    très court peut renvoyer une adresse publique puis une adresse interne. La
    validation en amont ne fait que réduire cette fenêtre, elle ne la ferme pas.
    Ici, on regarde l'adresse réellement contactée, ce qui rend le rebinding
    inoffensif : le corps n'est jamais lu.

    Limite assumée : la requête est déjà partie quand on arrive ici, httpx
    n'offrant pas de point d'arrêt entre connexion et envoi. Un service interne
    peut donc recevoir une requête, mais rien n'en revient à l'appelant.

    Sans `network_stream` (transport de test), le contrôle est sans objet et la
    réponse passe : le pair y est simulé, pas connecté.
    """
    stream = resp.extensions.get("network_stream")
    if stream is None:
        return
    try:
        server_addr = stream.get_extra_info("server_addr")
    except Exception:
        return
    if not server_addr:
        return
    try:
        peer = ipaddress.ip_address(str(server_addr[0]).strip("[]"))
    except ValueError:
        return
    if _is_private_ip(peer):
        raise _UnsafeRedirect(f"réponse refusée : {url} a résolu vers {peer}")


async def _hostname_resolves_public(hostname: str) -> bool:
    """Vérifie qu'un hostname ne résout pas vers une adresse privée.

    Premier filtre seulement : httpx refait sa propre résolution au moment de
    se connecter, et rien ne garantit qu'elle donnera le même résultat. C'est
    `_assert_peer_public`, appliqué à la réponse, qui tranche pour de bon.
    """
    now = time.time()
    cached = _dns_cache.get(hostname)
    if cached and now < cached[0]:
        return cached[1]
    try:
        results = await _getaddrinfo(hostname)
    except socket.gaierror as exc:
        # EAI_AGAIN = panne temporaire du résolveur, pas un nom inconnu. Le cas
        # se produit au démarrage du conteneur : la boucle FreshRSS part au bout
        # d'une minute et tombe parfois avant que le DNS ne réponde, ce qui
        # repousse la synchronisation d'un cycle entier. Un seul réessai suffit,
        # et il ne coûte rien aux noms réellement invalides, qui échouent avec
        # EAI_NONAME et sont rejetés immédiatement.
        if exc.errno != socket.EAI_AGAIN:
            return False
        logger.info("Résolution de %s temporairement indisponible, un réessai", hostname)
        await asyncio.sleep(_DNS_RETRY_DELAY)
        try:
            results = await _getaddrinfo(hostname)
        except OSError:
            return False
    except OSError:
        return False
    # Un échec n'est jamais mis en cache : le résolveur peut se rétablir.
    result = all(not _is_private_host(r[4][0]) for r in results)
    _dns_cache_store(hostname, now + _DNS_CACHE_TTL, result, now)
    return result


async def hostname_exists(hostname: str) -> bool | None:
    """True si le nom résout, False s'il n'existe pas, None si on ne peut pas savoir
    (résolveur en panne ou trop lent)."""
    try:
        await _getaddrinfo(hostname)
    except socket.gaierror as exc:
        missing = {socket.EAI_NONAME, getattr(socket, "EAI_NODATA", socket.EAI_NONAME)}
        return False if exc.errno in missing else None
    except (OSError, UnicodeError):
        return None
    return True


def _safe_url(url: str) -> bool:
    # Longueur contrôlée avant toute analyse : urlparse normalise l'hôte, et un
    # hôte géant fait de marques combinantes gelait l'application.
    if not url or len(url) > MAX_URL_LEN or url.startswith("//"):
        return False
    try:
        p = urlparse(url)
        if p.scheme not in ("http", "https") or not p.netloc:
            return False
        return not _is_private_host(p.hostname or "")
    except Exception:
        return False


# Une IP publique ne suffit pas : l'IP WAN, par réflexion NAT, mène aux services
# internes redirigés, et tout port d'un hôte public (SSH, Redis...) devient
# sondable. Seuls les ports web standard sont donc contactés.
_ALLOWED_PORTS = {80, 443}


def _port_allowed(url: str) -> bool:
    try:
        return httpx.URL(url).port in (None, *_ALLOWED_PORTS)
    except Exception:
        return False


async def _assert_public_url(url: str) -> bool:
    """Garde SSRF unique, à appeler avant toute requête sortante.

    Combine les deux contrôles auparavant recopiés dans _fetch_meta,
    proxy_image et _extract_reader : forme de l'URL + port web standard + IP
    littérale privée, puis résolution DNS pour les hostnames.

    Le port n'est pas contrôlé par `_safe_url` : un favori sur un port exotique
    reste enregistrable, il n'est simplement jamais récupéré par le serveur.
    """
    if not _safe_url(url) or not _port_allowed(url):
        return False
    host = (urlparse(url).hostname or "").strip("[]")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return await _hostname_resolves_public(host)
    return True  # IP littérale déjà validée par _safe_url


@asynccontextmanager
async def _safe_stream(method: str, url: str, same_host_only: bool = False, **kwargs):
    """Ouvre une requête sortante en validant CHAQUE saut de redirection.

    httpx avec follow_redirects=True suit un 302 vers une cible interne et ne
    laisse à l'appelant que l'URL finale : la requête interne a déjà été émise.
    On désactive donc le suivi automatique et on revalide la garde SSRF avant
    de suivre chaque Location.

    `same_host_only` refuse en plus tout changement d'hôte. À utiliser dès que
    la requête porte des identifiants (httpx rejoue le corps et les en-têtes sur
    un 307/308) : sans cela, une redirection les livrerait à l'hôte d'arrivée,
    fût-il public.

    L'appelant doit avoir validé `url` via _assert_public_url au préalable.
    """
    remaining = _MAX_REDIRECTS
    current = url
    # Le temps de cette chaîne seulement : certains sites posent un cookie puis
    # redirigent vers la même page, et boucleraient sans lui.
    jar = httpx.Cookies()
    async with asyncio.timeout(_TOTAL_DEADLINE):
        while True:
            async with _http_client.stream(method, current, follow_redirects=False,
                                           **_with_cookies(kwargs, jar, current)) as resp:
                # Adresse réellement contactée, et non celle qu'on avait résolue :
                # c'est ce qui ferme la fenêtre de rebinding DNS. Contrôlé à chaque
                # saut, la cible d'une redirection étant tout aussi rebindable.
                _assert_peer_public(resp, current)
                location = resp.headers.get("location") if resp.is_redirect else None
                if not location:
                    yield resp
                    return
                status = resp.status_code
                jar.extract_cookies(resp)
            # Comme un navigateur (RFC 9110) : 303, et 301/302 sur un POST, se
            # suivent en GET sans corps. Seuls 307/308 rejouent méthode et corps.
            if status == 303 or (status in (301, 302) and method.upper() == "POST"):
                if method.upper() != "HEAD":
                    method = "GET"
                kwargs = {k: v for k, v in kwargs.items() if k not in ("data", "json", "content", "files")}
            remaining -= 1
            if remaining < 0:
                raise _UnsafeRedirect("trop de redirections")
            previous = current
            current = str(httpx.URL(current).join(location))
            if not await _assert_public_url(current):
                raise _UnsafeRedirect(f"redirection refusée vers {current}")
            if same_host_only:
                # Schéma et port comptent autant que l'hôte : une redirection de
                # https vers http sur le même nom renverrait les identifiants en clair.
                cur, prev = httpx.URL(current), httpx.URL(previous)
                if (cur.scheme, cur.host, cur.port) != (prev.scheme, prev.host, prev.port):
                    raise _UnsafeRedirect(f"redirection hors hôte refusée vers {current}")


async def safe_request(
    method: str,
    url: str,
    max_bytes: int = _MAX_API_BYTES,
    same_host_only: bool = False,
    **kwargs,
) -> httpx.Response:
    """Requête sortante complète (corps lu et borné) derrière la garde SSRF.

    Équivalent de `client.request(...)` pour les appels dont on veut le corps
    d'un coup — API JSON, réponses courtes — là où `_safe_stream` sert les
    téléchargements. Valide l'URL de départ, revalide chaque redirection, et
    plafonne la taille lue.
    """
    if not await _assert_public_url(url):
        raise _UnsafeRedirect(f"URL refusée : {url}")
    async with _safe_stream(method, url, same_host_only=same_host_only, **kwargs) as resp:
        body = await _read_limited(resp, max_bytes)
        status, headers, request = resp.status_code, resp.headers, resp.request
    # `_read_limited` consomme la réponse en streaming, ce qui la décode déjà :
    # `body` est en clair. Recopier `Content-Encoding` tel quel ferait retenter
    # la décompression à la première lecture de `.text` ou `.json()`, sur un
    # contenu qui ne l'est plus — httpx lève alors « Error -3 while
    # decompressing data: incorrect header check ». `Content-Length` ne décrit
    # plus le corps rendu non plus.
    headers = httpx.Headers(headers)
    headers.pop("content-encoding", None)
    headers.pop("content-length", None)
    return httpx.Response(status_code=status, headers=headers, content=body, request=request)
