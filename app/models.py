from datetime import datetime, timezone
from typing import Optional, List
import secrets

from sqlalchemy import Index, event, text
from sqlmodel import SQLModel, Field, Relationship
# LinkGroupLink supprimé - remplacé par folder_id FK directe sur Link


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class LinkTagLink(SQLModel, table=True):
    __tablename__ = "link_tags"
    link_id: Optional[int] = Field(default=None, foreign_key="links.id", primary_key=True)
    tag_id: Optional[int] = Field(default=None, foreign_key="tags.id", primary_key=True)


class User(SQLModel, table=True):
    __tablename__ = "users"
    id: Optional[int] = Field(default=None, primary_key=True)
    oidc_sub: str = Field(unique=True, index=True)
    # Émetteur OIDC du compte, fixé à la première connexion : `sub` n'est unique
    # que chez un même fournisseur.
    oidc_iss: str = Field(default="", sa_column_kwargs={"server_default": ""})
    email: str = Field(default="")
    name: str = Field(default="")
    api_key: str = Field(default_factory=lambda: secrets.token_urlsafe(32))
    api_key_hmac: str = Field(default="")
    theme: str = Field(default="light")
    is_admin: bool = Field(default=False)
    # Droits retirés depuis le panneau : ADMIN_EMAIL ne les rend plus à la connexion.
    admin_revoked: bool = Field(default=False, sa_column_kwargs={"server_default": "0"})
    is_active: bool = Field(default=True)
    public_page_title: str = Field(default="Liens publics")
    public_slug: Optional[str] = Field(default=None, unique=True, index=True)
    tags_enabled: bool = Field(default=True)
    folders_enabled: bool = Field(default=True)
    # Langue de l'interface. NULL = pas de choix explicite : on négocie alors
    # depuis l'en-tête Accept-Language du navigateur. Voir docs/i18n.md.
    language: Optional[str] = Field(default=None)
    session_version: int = Field(default=0)
    created_at: datetime = Field(default_factory=_utcnow)

    links: List["Link"] = Relationship(back_populates="user")
    tags: List["Tag"] = Relationship(back_populates="user")
    folders: List["Folder"] = Relationship(back_populates="user")


class AccountCounter(SQLModel, table=True):
    """Dernier identifiant de compte attribué (une seule ligne).

    SQLite redonne l'identifiant du dernier compte supprimé au suivant : une
    tâche encore en cours, ou un ancien cookie, visait alors un autre compte."""
    __tablename__ = "account_counter"
    id: Optional[int] = Field(default=None, primary_key=True)
    last_id: int = Field(default=0)


@event.listens_for(User, "before_insert")
def _never_reuse_account_id(_mapper, connection, user) -> None:
    if user.id is not None:
        return
    last = connection.execute(text(
        "SELECT MAX(COALESCE((SELECT MAX(id) FROM users), 0),"
        " COALESCE((SELECT last_id FROM account_counter WHERE id = 1), 0))")).scalar_one()
    user.id = last + 1
    connection.execute(text(
        "INSERT INTO account_counter(id, last_id) VALUES (1, :n)"
        " ON CONFLICT(id) DO UPDATE SET last_id = :n"), {"n": user.id})


class RetiredSlug(SQLModel, table=True):
    """Ancienne adresse de page publique, réservée au compte qui l'a portée :
    un autre compte récupérerait sinon ses visiteurs et ses abonnés RSS."""
    __tablename__ = "retired_slugs"
    slug: str = Field(primary_key=True)
    user_id: int


class Tag(SQLModel, table=True):
    __tablename__ = "tags"
    # Une étiquette par nom et par compte, noms en minuscules (voir
    # `get_or_create_tags`). Sur une base existante, l'index est posé par
    # `init_db` après la fusion des doublons de casse.
    __table_args__ = (Index("ux_tags_user_name", "user_id", "name", unique=True),)
    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="users.id")
    name: str

    user: Optional[User] = Relationship(back_populates="tags")
    links: List["Link"] = Relationship(back_populates="tags", link_model=LinkTagLink)


class Folder(SQLModel, table=True):
    __tablename__ = "folders"
    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="users.id")
    name: str
    is_public: bool = Field(default=False)
    parent_id: Optional[int] = Field(default=None)
    sort_order: int = Field(default=0)

    user: Optional[User] = Relationship(back_populates="folders")
    links: List["Link"] = Relationship(back_populates="folder")


class Link(SQLModel, table=True):
    __tablename__ = "links"
    # Une URL par compte. Sans contrainte, l'édition d'un lien vers une URL déjà
    # enregistrée, ou deux ajouts simultanés, créaient des doublons. Sur une
    # base existante, l'index est posé par `init_db` (s'il n'y a pas de doublon).
    __table_args__ = (Index("ux_links_user_url", "user_id", "url", unique=True),)
    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="users.id")
    url: str
    title: str = Field(default="")
    description: str = Field(default="")
    favicon_url: str = Field(default="")
    thumbnail_url: str = Field(default="")
    note: str = Field(default="")
    is_public: bool = Field(default=False)
    archived_url: Optional[str] = Field(default=None)
    archived_at: Optional[datetime] = Field(default=None)
    archive_status: Optional[str] = Field(default=None)  # None | pending | ok | failed
    folder_id: Optional[int] = Field(default=None, foreign_key="folders.id")
    freshrss_item_id: Optional[str] = Field(default=None)
    is_broken: Optional[bool] = Field(default=None)
    check_status: Optional[int] = Field(default=None)
    last_checked_at: Optional[datetime] = Field(default=None)
    reader_html: Optional[str] = Field(default=None)
    reader_title: Optional[str] = Field(default=None)
    reader_extracted_at: Optional[datetime] = Field(default=None)
    reader_failed: bool = Field(default=False)
    created_at: datetime = Field(default_factory=_utcnow)
    updated_at: datetime = Field(default_factory=_utcnow)

    user: Optional[User] = Relationship(back_populates="links")
    tags: List[Tag] = Relationship(back_populates="links", link_model=LinkTagLink, sa_relationship_kwargs={"lazy": "selectin"})
    folder: Optional[Folder] = Relationship(back_populates="links", sa_relationship_kwargs={"lazy": "selectin"})


class FreshRSSConfig(SQLModel, table=True):
    __tablename__ = "freshrss_configs"
    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="users.id", unique=True, index=True)
    freshrss_url: str = Field(default="")
    freshrss_user: str = Field(default="")
    freshrss_token: str = Field(default="")
    group_name: str = Field(default="FreshRSS")
    # Dossier d'import, suivi par identifiant : le retrouver par son nom
    # faisait créer un nouveau dossier après un renommage, et la synchro
    # suivante désétoilait alors tous les articles restés dans l'ancien.
    # NULL = pas encore rattaché (config antérieure) : repli sur `group_name`.
    folder_id: Optional[int] = Field(default=None)
    is_enabled: bool = Field(default=False)
    last_sync: Optional[datetime] = Field(default=None)
    synced_count: int = Field(default=0)


class FeedImportConfig(SQLModel, table=True):
    """Flux RSS/Atom dont chaque entrée devient un lien.
    Plusieurs par compte, chacun avec son dossier et son intervalle."""
    __tablename__ = "feed_import_configs"
    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="users.id", index=True)
    # Chiffrée : un flux privé porte son jeton d'accès dans l'URL.
    feed_url: str = Field(default="")
    group_name: str = Field(default="Feeds")
    # URL déjà importées (une par ligne, les plus récentes d'abord) : un lien
    # supprimé ou purgé ne revient pas tant qu'il reste dans le flux.
    seen_urls: str = Field(default="")
    is_enabled: bool = Field(default=False)
    last_sync: Optional[datetime] = Field(default=None)
    synced_count: int = Field(default=0)
    interval_minutes: int = Field(default=30)
    last_error: str = Field(default="")
