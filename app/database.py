import logging
import sqlite3
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlmodel import create_engine, Session, SQLModel

from .config import settings
from .crypto import encrypt, hmac_key, is_encrypted
from .fts_schema import (FTS_REBUILD_SELECT, FTS_TABLE, FTS_TRIGGERS,
                         TRIGGER_MARKER, TRIGGER_NAMES)

logger = logging.getLogger("excerpta.database")

engine = create_engine(
    settings.database_url,
    connect_args={"check_same_thread": False},
)


@event.listens_for(Engine, "connect")
def _set_sqlite_pragmas(dbapi_conn, _record):
    if isinstance(dbapi_conn, sqlite3.Connection):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA foreign_keys=ON")
        # Perf : sûr sous WAL. synchronous=NORMAL réduit les fsync, busy_timeout
        # évite les "database is locked", cache/mmap/temp accélèrent les lectures.
        cur.execute("PRAGMA synchronous=NORMAL")
        cur.execute("PRAGMA busy_timeout=5000")
        cur.execute("PRAGMA cache_size=-16000")   # ~16 Mo de page cache
        cur.execute("PRAGMA temp_store=MEMORY")
        cur.execute("PRAGMA mmap_size=134217728")  # 128 Mo I/O mappé
        cur.close()


def _rebuild_fts(con) -> None:
    """Repeuple `fts_links` depuis `links` et `link_tags`."""
    con.execute("DELETE FROM fts_links")
    con.executemany(
        "INSERT INTO fts_links(rowid, title, description, note, url, tags)"
        " VALUES (?,?,?,?,?,?)",
        con.execute(FTS_REBUILD_SELECT).fetchall(),
    )


def _merge_tag_case_duplicates(con) -> bool:
    """Passe les étiquettes en minuscules et fusionne celles qui ne diffèrent que
    par la casse ou les espaces. Retourne True si quelque chose a changé.

    Les noms sont normalisés à la création depuis le 2026-09-25
    (`get_or_create_tags`), mais les étiquettes plus anciennes (saisies, import
    Linkding) gardaient leur casse : « Python » existant, le lien suivant tagué
    Python créait une seconde étiquette « python » à côté. Normalisation en
    Python et non en SQL : `lower()` de SQLite ignore tout ce qui n'est pas ASCII
    (« Été » resterait « Été »).
    """
    groups: dict[tuple, list] = {}
    for tag_id, user_id, name in con.execute("SELECT id, user_id, name FROM tags ORDER BY id"):
        norm = (name or "").strip().lower()
        if norm:
            groups.setdefault((user_id, norm), []).append((tag_id, name))
    changed = False
    for (_user_id, norm), tags in groups.items():
        # On garde de préférence l'étiquette déjà normalisée, sinon la plus ancienne.
        keep = next((t for t in tags if t[1] == norm), tags[0])[0]
        for tag_id, _name in tags:
            if tag_id == keep:
                continue
            con.execute(
                "INSERT OR IGNORE INTO link_tags (link_id, tag_id)"
                " SELECT link_id, ? FROM link_tags WHERE tag_id = ?",
                (keep, tag_id),
            )
            con.execute("DELETE FROM link_tags WHERE tag_id = ?", (tag_id,))
            con.execute("DELETE FROM tags WHERE id = ?", (tag_id,))
            changed = True
        if next(n for i, n in tags if i == keep) != norm:
            con.execute("UPDATE tags SET name = ? WHERE id = ?", (norm, keep))
            changed = True
    if changed:
        logger.info("Étiquettes : casse normalisée et doublons fusionnés")
    return changed


def _create_unique_index(con, name: str, table: str, cols: str) -> None:
    """Pose un index unique, ou avertit si des doublons existants l'empêchent.

    Une base où des doublons ont déjà été écrits ne doit pas empêcher le
    démarrage : l'avertissement dit quoi nettoyer, et la création est retentée
    à chaque démarrage.
    """
    try:
        con.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS {name} ON {table}({cols})")
    except sqlite3.IntegrityError:
        dups = con.execute(
            f"SELECT COUNT(*) FROM (SELECT 1 FROM {table} GROUP BY {cols} HAVING COUNT(*) > 1)"
        ).fetchone()[0]
        logger.warning(
            "Index unique %s non posé : %d valeur(s) en double dans %s(%s). "
            "Supprimer les doublons, l'index sera créé au prochain démarrage.",
            name, dups, table, cols,
        )


def init_db():
    SQLModel.metadata.create_all(engine)
    db_path = settings.database_url.removeprefix("sqlite:///")
    con = sqlite3.connect(db_path)
    # Connexion distincte de l'engine : les PRAGMA de _set_sqlite_pragmas ne s'y
    # appliquent pas. Sans busy_timeout, deux démarrages concurrents (workers,
    # redéploiement recouvrant) échouent sur "database is locked".
    con.execute("PRAGMA busy_timeout=5000")
    # Migration FTS : si l'ancienne table contentless (link_id UNINDEXED, content='')
    # est présente, la supprimer pour la recréer correctement avec rowid.
    fts_sql = con.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='fts_links'"
    ).fetchone()
    legacy_table = bool(fts_sql) and "content=''" in fts_sql[0]
    if legacy_table:
        con.execute("DROP TABLE IF EXISTS fts_links")
        for trigger in TRIGGER_NAMES:
            con.execute(f"DROP TRIGGER IF EXISTS {trigger}")
    con.execute(FTS_TABLE)

    # Migration des déclencheurs : les anciens réinséraient `tags = ''` à chaque
    # UPDATE sur `links`, ce qui vidait les étiquettes de l'index dès qu'un lien
    # était déplacé, archivé ou enrichi. Les nouveaux relisent `link_tags`. La
    # présence du marqueur dans le SQL stocké rend la migration idempotente.
    trigger_sql = con.execute(
        "SELECT sql FROM sqlite_master WHERE type='trigger' AND name='links_au'"
    ).fetchone()
    stale_triggers = bool(trigger_sql) and TRIGGER_MARKER not in (trigger_sql[0] or "")
    if stale_triggers:
        for trigger in TRIGGER_NAMES:
            con.execute(f"DROP TRIGGER IF EXISTS {trigger}")
    for stmt in FTS_TRIGGERS:
        con.execute(stmt)

    # Un index laissé par les anciens déclencheurs a perdu les étiquettes des
    # liens modifiés depuis leur création : on le reconstruit une fois.
    if legacy_table or stale_triggers:
        _rebuild_fts(con)
    # Migrations idempotentes
    cols = {r[1] for r in con.execute("PRAGMA table_info(links)").fetchall()}
    if "freshrss_item_id" not in cols:
        con.execute("ALTER TABLE links ADD COLUMN freshrss_item_id TEXT")
    user_cols = {r[1] for r in con.execute("PRAGMA table_info(users)").fetchall()}
    if "oidc_iss" not in user_cols:
        con.execute("ALTER TABLE users ADD COLUMN oidc_iss TEXT NOT NULL DEFAULT ''")
    if "public_page_title" not in user_cols:
        con.execute("ALTER TABLE users ADD COLUMN public_page_title TEXT NOT NULL DEFAULT 'Liens publics'")
    # Migration groups → folders (ancienne DB)
    # Note : create_all() crée `folders` avant ce code, donc on détecte via la présence de `groups`
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    if "groups" in tables:
        # Migrer chaque groupe vers un dossier correspondant (même nom+user) ou en créer un
        for gid, gname, guid, gparent in con.execute(
            "SELECT id, name, user_id, parent_id FROM groups"
        ).fetchall():
            existing = con.execute(
                "SELECT id FROM folders WHERE name=? AND user_id=?", (gname, guid)
            ).fetchone()
            if existing:
                fid = existing[0]
            else:
                con.execute(
                    "INSERT INTO folders(name, user_id, parent_id, is_public, sort_order) VALUES(?,?,?,0,0)",
                    (gname, guid, gparent),
                )
                fid = con.execute("SELECT last_insert_rowid()").fetchone()[0]
            if "link_groups" in tables:
                con.execute(
                    "UPDATE links SET folder_id=? WHERE id IN "
                    "(SELECT link_id FROM link_groups WHERE group_id=?)",
                    (fid, gid),
                )
        if "link_groups" in tables:
            con.execute("DROP TABLE link_groups")
        con.execute("DROP TABLE groups")
    # Migrations additionnelles sur folders
    if "folders" in tables or "groups" in tables:
        fcols = [r[1] for r in con.execute("PRAGMA table_info(folders)").fetchall()]
        if "sort_order" not in fcols:
            con.execute("ALTER TABLE folders ADD COLUMN sort_order INTEGER NOT NULL DEFAULT 0")
        lcols_f = [r[1] for r in con.execute("PRAGMA table_info(links)").fetchall()]
        if "folder_id" not in lcols_f:
            con.execute("ALTER TABLE links ADD COLUMN folder_id INTEGER REFERENCES folders(id)")

    ucols = [r[1] for r in con.execute("PRAGMA table_info(users)").fetchall()]
    if "is_admin" not in ucols:
        con.execute("ALTER TABLE users ADD COLUMN is_admin INTEGER NOT NULL DEFAULT 0")
    if "admin_revoked" not in ucols:
        con.execute("ALTER TABLE users ADD COLUMN admin_revoked INTEGER NOT NULL DEFAULT 0")
    if "is_active" not in ucols:
        con.execute("ALTER TABLE users ADD COLUMN is_active INTEGER NOT NULL DEFAULT 1")
    if "session_version" not in ucols:
        con.execute("ALTER TABLE users ADD COLUMN session_version INTEGER NOT NULL DEFAULT 0")
    if "public_slug" not in ucols:
        con.execute("ALTER TABLE users ADD COLUMN public_slug TEXT")
        con.execute("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_public_slug ON users(public_slug)")
    if "language" not in ucols:
        # NULL volontairement : distingue « pas encore choisi », où l'on négocie
        # depuis Accept-Language, de « a choisi l'anglais ».
        con.execute("ALTER TABLE users ADD COLUMN language TEXT")
    if "tags_enabled" not in ucols:
        con.execute("ALTER TABLE users ADD COLUMN tags_enabled INTEGER NOT NULL DEFAULT 1")
    if "folders_enabled" not in ucols:
        con.execute("ALTER TABLE users ADD COLUMN folders_enabled INTEGER NOT NULL DEFAULT 1")
    # Backfill des slugs manquants (multi-tenant page publique)
    from .utils import slugify
    missing = con.execute(
        "SELECT id, name FROM users WHERE public_slug IS NULL OR public_slug = ''"
    ).fetchall()
    if missing:
        taken = {
            r[0] for r in con.execute(
                "SELECT public_slug FROM users WHERE public_slug IS NOT NULL AND public_slug != ''"
            ).fetchall()
        }
        if "retired_slugs" in tables:
            taken |= {r[0] for r in con.execute("SELECT slug FROM retired_slugs")}
        for uid, name in missing:
            base = slugify(name) or f"u{uid}"
            slug = base
            n = 0
            while slug in taken:
                n += 1
                slug = f"{base}-{uid}" if n == 1 else f"{base}-{uid}-{n}"
            con.execute("UPDATE users SET public_slug = ? WHERE id = ?", (slug, uid))
            taken.add(slug)
    lcols = [r[1] for r in con.execute("PRAGMA table_info(links)").fetchall()]
    if "thumbnail_url" not in lcols:
        con.execute("ALTER TABLE links ADD COLUMN thumbnail_url TEXT NOT NULL DEFAULT ''")
    if "is_broken" not in lcols:
        con.execute("ALTER TABLE links ADD COLUMN is_broken INTEGER")
    if "check_status" not in lcols:
        con.execute("ALTER TABLE links ADD COLUMN check_status INTEGER")
    if "last_checked_at" not in lcols:
        con.execute("ALTER TABLE links ADD COLUMN last_checked_at TEXT")
    if "reader_html" not in lcols:
        con.execute("ALTER TABLE links ADD COLUMN reader_html TEXT")
    if "reader_title" not in lcols:
        con.execute("ALTER TABLE links ADD COLUMN reader_title TEXT")
    if "reader_extracted_at" not in lcols:
        con.execute("ALTER TABLE links ADD COLUMN reader_extracted_at TEXT")
    if "reader_failed" not in lcols:
        con.execute("ALTER TABLE links ADD COLUMN reader_failed INTEGER NOT NULL DEFAULT 0")
    if "archive_status" not in lcols:
        con.execute("ALTER TABLE links ADD COLUMN archive_status TEXT")

    # Chiffrement api_key + ajout api_key_hmac
    ucols = [r[1] for r in con.execute("PRAGMA table_info(users)").fetchall()]
    if "api_key_hmac" not in ucols:
        con.execute("ALTER TABLE users ADD COLUMN api_key_hmac TEXT")
    rows = con.execute("SELECT id, api_key FROM users WHERE api_key_hmac IS NULL").fetchall()
    for row_id, api_key in rows:
        if api_key is None:
            continue
        if not is_encrypted(api_key):
            enc = encrypt(api_key)
            hm = hmac_key(api_key)
            con.execute("UPDATE users SET api_key = ?, api_key_hmac = ? WHERE id = ?",
                        (enc, hm, row_id))
        else:
            from .crypto import decrypt
            hm = hmac_key(decrypt(api_key))
            con.execute("UPDATE users SET api_key_hmac = ? WHERE id = ?", (hm, row_id))

    # Chiffrement freshrss_token
    if con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='freshrss_configs'"
    ).fetchone():
        fr_cols = {r[1] for r in con.execute("PRAGMA table_info(freshrss_configs)").fetchall()}
        if "folder_id" not in fr_cols:
            # Laissé NULL : la synchro suivante rattache le dossier existant
            # par son nom, puis le suit par identifiant.
            con.execute("ALTER TABLE freshrss_configs ADD COLUMN folder_id INTEGER")
        for row_id, token in con.execute(
            "SELECT id, freshrss_token FROM freshrss_configs"
        ).fetchall():
            if token and not is_encrypted(token):
                con.execute(
                    "UPDATE freshrss_configs SET freshrss_token = ? WHERE id = ?",
                    (encrypt(token), row_id),
                )

    if con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='feed_import_configs'"
    ).fetchone():
        fi_cols = {r[1] for r in con.execute("PRAGMA table_info(feed_import_configs)").fetchall()}
        if "seen_urls" not in fi_cols:
            con.execute("ALTER TABLE feed_import_configs ADD COLUMN seen_urls TEXT NOT NULL DEFAULT ''")
        if "interval_minutes" not in fi_cols:
            con.execute("ALTER TABLE feed_import_configs ADD COLUMN interval_minutes INTEGER NOT NULL DEFAULT 30")
        if "last_error" not in fi_cols:
            con.execute("ALTER TABLE feed_import_configs ADD COLUMN last_error TEXT NOT NULL DEFAULT ''")
        # v1.5.0 : un seul flux par compte (index unique) ; plusieurs désormais.
        for _seq, name, unique, *_ in con.execute("PRAGMA index_list(feed_import_configs)").fetchall():
            if name == "ix_feed_import_configs_user_id" and unique:
                con.execute("DROP INDEX ix_feed_import_configs_user_id")
                con.execute("CREATE INDEX ix_feed_import_configs_user_id ON feed_import_configs (user_id)")

    # Étiquettes : normalisation de la casse avant de poser l'unicité.
    if _merge_tag_case_duplicates(con):
        _rebuild_fts(con)
    _create_unique_index(con, "ux_tags_user_name", "tags", "user_id, name")
    _create_unique_index(con, "ux_links_user_url", "links", "user_id, url")

    # Index de performance
    con.execute("CREATE INDEX IF NOT EXISTS idx_links_user_url ON links(user_id, url)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_links_user_created ON links(user_id, created_at DESC)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_tags_user_id ON tags(user_id)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_folders_user_id ON folders(user_id)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_link_tags_tag_id ON link_tags(tag_id)")
    con.execute("CREATE INDEX IF NOT EXISTS idx_links_folder_id ON links(folder_id)")

    con.commit()
    con.close()


def get_session():
    """Session de la requête, à injecter avec `Depends(get_session, scope="function")`.

    Sans `scope="function"`, FastAPI ne la ferme qu'après la réponse ET les tâches
    de fond : une route qui relit un objet après son commit (`link.id`) gardait
    alors une connexion pendant toute la récupération des métadonnées et
    l'archivage. Quinze ajouts simultanés épuisaient le pool (5+10), et l'attente
    d'une connexion, synchrone, gelait toute l'application.
    """
    with Session(engine) as session:
        yield session


def release_connection(session: Session) -> None:
    """Rend la connexion au pool avant une attente réseau, sans fermer la session.

    Une session garde la sienne jusqu'au commit, même après une simple lecture.
    Les objets chargés expirent : relever avant l'appel les valeurs utiles
    pendant l'attente, car les relire reprendrait une connexion.
    """
    session.commit()


def bind_known_issuer() -> None:
    """Rattache les comptes sans émetteur au fournisseur OIDC en place. Sinon, après
    un changement de fournisseur, le premier `sub` identique ouvrait le compte."""
    if not settings.oidc_issuer:
        return
    from sqlalchemy import text as _text

    with Session(engine) as session:
        session.execute(_text("UPDATE users SET oidc_iss = :iss WHERE oidc_iss = '' AND oidc_sub NOT LIKE 'demo:%'"),
                        {"iss": settings.oidc_issuer.rstrip("/")})
        session.commit()


def fail_interrupted_archives() -> None:
    """Au démarrage, passe en échec les archivages interrompus par l'arrêt.

    Les tâches de fond meurent avec le processus : un lien resté « pending »
    affichait un sablier définitif, sans bouton pour réessayer. Suppose un seul
    processus uvicorn, comme dans le Dockerfile.
    """
    from sqlalchemy import text as _text

    with Session(engine) as session:
        session.execute(_text("UPDATE links SET archive_status = 'failed' WHERE archive_status = 'pending'"))
        session.commit()


def cleanup_freshrss_tag() -> None:
    """Migration unique idempotente : retire le tag 'freshrss' (redondant avec
    le dossier FreshRSS) de tous les liens, supprime le tag, et rafraîchit le
    FTS des liens affectés avec leurs tags restants. Ne fait rien si absent."""
    from sqlmodel import select
    from sqlalchemy import text as _text
    from .models import Tag, Link, LinkTagLink
    from .utils import refresh_link_fts

    with Session(engine) as session:
        tags = list(session.exec(select(Tag).where(Tag.name == "freshrss")).all())
        if not tags:
            return
        tag_ids = [t.id for t in tags]
        # Paramètres liés plutôt qu'une interpolation en f-string : les ids sont
        # des entiers issus de la base, donc inoffensifs ici, mais le motif
        # n'a pas à exister dans le code.
        params = {f"t{i}": tid for i, tid in enumerate(tag_ids)}
        ph = ", ".join(f":{k}" for k in params)
        affected_ids = [
            r[0] for r in session.execute(
                _text(f"SELECT DISTINCT link_id FROM link_tags WHERE tag_id IN ({ph})"), params
            ).fetchall()
        ]
        session.execute(_text(f"DELETE FROM link_tags WHERE tag_id IN ({ph})"), params)
        for t in tags:
            session.delete(t)
        session.flush()
        for lid in affected_ids:
            link = session.get(Link, lid)
            if link:
                remaining = list(session.exec(
                    select(Tag).join(LinkTagLink, LinkTagLink.tag_id == Tag.id)
                    .where(LinkTagLink.link_id == lid)
                ).all())
                refresh_link_fts(session, link, remaining)
        session.commit()
