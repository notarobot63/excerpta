"""Constantes partagées entre les sous-modules du package `links` (et
réexportées par `api.py` pour la validation des payloads mobiles)."""

PER_PAGE = 30
MAX_TAGS_PER_LINK = 50
MAX_TITLE_LEN = 500
MAX_DESC_LEN = 2000
MAX_NOTE_LEN = 50_000
MAX_URL_LEN = 2000  # adresses reçues d'un flux ou d'une API
