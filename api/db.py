"""Criação de engines compatível com servidor dedicado e serverless.

Na Hetzner mantém o pool histórico. No Vercel (ou com
``LICITARADAR_STAGING_LOAD=1``) usa NullPool: cada invocação abre conexões
curtas e o pooler do Neon (URL ``-pooler``) faz o pooling de verdade.
"""
import os

from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool


def normalize_db_url(db_url):
    if not db_url:
        return db_url
    if db_url.startswith("postgres://"):
        db_url = "postgresql://" + db_url[len("postgres://"):]
    # O projeto instala psycopg2; URL genérica do Neon faria o SQLAlchemy
    # procurar psycopg v3.
    if db_url.startswith("postgresql://"):
        db_url = "postgresql+psycopg2://" + db_url[len("postgresql://"):]
    return db_url


def is_serverless():
    return bool(os.getenv("VERCEL")) or os.getenv("LICITARADAR_STAGING_LOAD") == "1"


def create_db_engine(db_url):
    db_url = normalize_db_url(db_url)
    if is_serverless():
        return create_engine(db_url, poolclass=NullPool, pool_pre_ping=True)
    return create_engine(db_url, pool_size=10, max_overflow=20, pool_pre_ping=True)
