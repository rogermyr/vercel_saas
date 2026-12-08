"""Carga reduzida de staging (Vercel + Neon free).

Diferenças para o pipeline completo da Hetzner:
- poucas modalidades, janela curta e teto de páginas por invocação;
- cada invocação processa UM chunk (coleta, itens ou silver), salva o
  checkpoint em ``carga_reduzida_estado`` e retorna o progresso;
- tetos rígidos de retenção: o bronze (JSONB integral, maior custo de
  armazenamento) é expurgado assim que vira silver, e o silver é podado
  para no máximo ``max_licitacoes_retidas``/``max_itens_retidos``,
  preservando itens acompanhados ou já analisados;
- orçamento de tempo por invocação para retornar antes do timeout da
  function, mesmo se uma modalidade/página demorar.

Com ``concluir_com_itens`` a carga pode ser encerrada só com as
licitações cujos itens já foram coletados: as pendentes de itens são
descartadas do bronze e o silver processa apenas as que têm itens.

Nada aqui roda sem disparo manual autenticado (ver app.py). O pipeline
completo (crawler/item_collector/silver_processor) não muda de
comportamento fora deste modo.
"""
import json
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import requests
from sqlalchemy import text

from api.db import create_db_engine

logger = logging.getLogger(__name__)

PNCP_ATUALIZACAO_URL = "https://pncp.gov.br/api/consulta/v1/contratacoes/atualizacao"
PNCP_ITENS_URL = "https://pncp.gov.br/api/pncp/v1/orgaos/{cnpj}/compras/{ano}/{seq}/itens"

# O PNCP pode levar bem mais de 15s para responder a partir da function;
# o timeout de leitura sobe para até 30s, sempre limitado pelo tempo que
# resta do orçamento do chunk (com reserva para gravar e responder).
PNCP_READ_TIMEOUT_CAP = 30
PNCP_CONNECT_TIMEOUT = 5
PNCP_TIME_RESERVE = 3
PNCP_MAX_ATTEMPTS = 2
PNCP_RETRY_BACKOFF = 1
PNCP_TRANSIENT_STATUS = {429, 502, 503, 504}

# Fase silver: lote pequeno por invocação e commit por sub-lote. A
# function tem maxDuration de 60s e cada registro custa duas queries;
# 200 licitações + 1.000 itens com commit só no fim estourava o teto
# (504) e revertia tudo. Com sub-lotes, o progresso parcial persiste
# mesmo se a invocação for interrompida, e o deadline é checado dentro
# dos loops para retornar antes do timeout.
SILVER_LICITACOES_POR_INVOCACAO = 50
SILVER_ITENS_POR_INVOCACAO = 200
SILVER_SUBLOTE_LICITACOES = 10
SILVER_SUBLOTE_ITENS = 50
SILVER_TIME_RESERVE = 5


def silver_pode_continuar(time_left, reserve=SILVER_TIME_RESERVE):
    """True se ainda cabe processar mais um sub-lote silver."""
    return float(time_left) > reserve


class PncpTransientError(RuntimeError):
    """Falha transitória do PNCP: repetir a chamada retoma o chunk.

    O checkpoint só avança depois de uma página/licitação gravada, então
    repetir a invocação não duplica escrita (upserts idempotentes).
    """


def pncp_read_timeout(time_left, cap=PNCP_READ_TIMEOUT_CAP, reserve=PNCP_TIME_RESERVE):
    """Timeout de leitura que cabe no orçamento restante do chunk."""
    return max(0.0, min(float(cap), float(time_left) - reserve))

# Tetos rígidos: nem env nem parâmetro passam daqui (proteção do Neon free).
HARD_CAPS = {
    "janela_dias": 7,
    "paginas_por_invocacao": 5,
    "licitacoes_por_invocacao": 250,
    "licitacoes_itens_por_invocacao": 25,
    "itens_por_licitacao": 100,
    "max_licitacoes_retidas": 5000,
    "max_itens_retidos": 20000,
    "orcamento_segundos": 50,
    "modalidades": 4,
}


def _clamp_int(value, default, minimum, maximum):
    try:
        value = int(value)
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(value, maximum))


def parse_modalidades(raw, default=(6, 8)):
    """Aceita '6,8', [6, 8] ou None; valida 1-15, deduplica e limita."""
    if raw is None or raw == "":
        values = list(default)
    elif isinstance(raw, (list, tuple)):
        values = list(raw)
    else:
        values = str(raw).replace(";", ",").split(",")
    parsed = []
    for value in values:
        try:
            code = int(str(value).strip())
        except (TypeError, ValueError):
            continue
        if 1 <= code <= 15 and code not in parsed:
            parsed.append(code)
    if not parsed:
        parsed = list(default)
    return parsed[: HARD_CAPS["modalidades"]]


@dataclass
class StagingLoadConfig:
    modalidades: list = field(default_factory=lambda: [6, 8])  # pregão eletrônico, dispensa
    janela_dias: int = 2
    paginas_por_invocacao: int = 2
    tamanho_pagina: int = 50
    licitacoes_itens_por_invocacao: int = 10
    itens_por_licitacao: int = 50
    max_licitacoes_retidas: int = 1000
    max_itens_retidos: int = 5000
    orcamento_segundos: int = 40

    @property
    def licitacoes_por_invocacao(self):
        return min(
            self.paginas_por_invocacao * self.tamanho_pagina,
            HARD_CAPS["licitacoes_por_invocacao"],
        )

    @classmethod
    def from_env_and_params(cls, params=None):
        params = params or {}

        def pick(name, env_name, default):
            if params.get(name) is not None:
                return params[name]
            return os.getenv(env_name, default)

        return cls(
            modalidades=parse_modalidades(
                pick("modalidades", "STAGING_LOAD_MODALIDADES", None)
            ),
            janela_dias=_clamp_int(
                pick("janela_dias", "STAGING_LOAD_JANELA_DIAS", 2),
                2, 1, HARD_CAPS["janela_dias"],
            ),
            paginas_por_invocacao=_clamp_int(
                pick("paginas", "STAGING_LOAD_PAGINAS_POR_INVOCACAO", 2),
                2, 1, HARD_CAPS["paginas_por_invocacao"],
            ),
            licitacoes_itens_por_invocacao=_clamp_int(
                pick("licitacoes_itens", "STAGING_LOAD_LICITACOES_ITENS", 10),
                10, 1, HARD_CAPS["licitacoes_itens_por_invocacao"],
            ),
            itens_por_licitacao=_clamp_int(
                pick("itens_por_licitacao", "STAGING_LOAD_ITENS_POR_LICITACAO", 50),
                50, 1, HARD_CAPS["itens_por_licitacao"],
            ),
            max_licitacoes_retidas=_clamp_int(
                pick("max_licitacoes", "STAGING_LOAD_MAX_LICITACOES", 1000),
                1000, 10, HARD_CAPS["max_licitacoes_retidas"],
            ),
            max_itens_retidos=_clamp_int(
                pick("max_itens", "STAGING_LOAD_MAX_ITENS", 5000),
                5000, 10, HARD_CAPS["max_itens_retidos"],
            ),
            orcamento_segundos=_clamp_int(
                pick("orcamento_segundos", "STAGING_LOAD_ORCAMENTO_SEGUNDOS", 40),
                40, 5, HARD_CAPS["orcamento_segundos"],
            ),
        )


def advance_page_state(modalidades, modalidade_idx, pagina, total_paginas):
    """Próximo (modalidade_idx, pagina) ou None se a coleta acabou."""
    if pagina < total_paginas:
        return modalidade_idx, pagina + 1
    if modalidade_idx + 1 < len(modalidades):
        return modalidade_idx + 1, 1
    return None


def excess_to_prune(current, cap):
    return max(0, int(current) - int(cap))


def can_conclude_with_items(fase, licitacoes_com_itens):
    """Concluir só com os itens já coletados exige algo para concluir.

    Sem nenhuma licitação com itens no bronze, descartar as pendentes
    esvaziaria o staging; nesse caso a chamada não descarta nada e a
    carga segue o fluxo normal (coleta/itens).
    """
    return fase in ("coleta", "itens", "silver") and int(licitacoes_com_itens) > 0


DDL = [
    """
    CREATE TABLE IF NOT EXISTS bronze_pncp_licitacoes (
        id SERIAL PRIMARY KEY,
        identificador_pncp VARCHAR UNIQUE NOT NULL,
        data_publicacao TIMESTAMP NOT NULL,
        codigo_modalidade INTEGER NOT NULL,
        payload JSONB NOT NULL,
        status_processamento VARCHAR DEFAULT 'PENDING',
        status_itens VARCHAR DEFAULT 'PENDING',
        ingested_at TIMESTAMP DEFAULT now()
    )
    """,
    "ALTER TABLE bronze_pncp_licitacoes ADD COLUMN IF NOT EXISTS status_itens VARCHAR DEFAULT 'PENDING'",
    """
    CREATE TABLE IF NOT EXISTS bronze_pncp_itens (
        id SERIAL PRIMARY KEY,
        licitacao_identificador VARCHAR,
        payload JSONB NOT NULL,
        status_processamento VARCHAR DEFAULT 'PENDING',
        ingested_at TIMESTAMP DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS progresso_coleta (
        codigo_modalidade INTEGER PRIMARY KEY,
        ultima_data_publicacao TIMESTAMP,
        data_atualizacao TIMESTAMP DEFAULT now()
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS carga_reduzida_estado (
        id INTEGER PRIMARY KEY,
        fase VARCHAR NOT NULL DEFAULT 'coleta',
        janela_inicio DATE,
        janela_fim DATE,
        modalidade_idx INTEGER NOT NULL DEFAULT 0,
        pagina INTEGER NOT NULL DEFAULT 1,
        total_paginas INTEGER,
        atualizado_em TIMESTAMP DEFAULT now()
    )
    """,
]


class StagingLoader:
    def __init__(self, db_url, config=None, session_factory=None, http_get=None, sleep=None):
        self.config = config or StagingLoadConfig.from_env_and_params()
        self.engine = create_db_engine(db_url)
        if session_factory is None:
            from sqlalchemy.orm import sessionmaker

            session_factory = sessionmaker(bind=self.engine)
        self.Session = session_factory
        self.http_get = http_get or requests.get
        self.sleep = sleep or time.sleep
        self.deadline = None
        self._chunk_progress = {}

    # ---------- infraestrutura ----------
    def _time_left(self):
        return self.deadline - time.monotonic()

    def _pncp_get(self, url, params, contexto):
        """GET no PNCP com timeout dimensionado pelo orçamento do chunk.

        Retry curto (1x, com backoff) só para timeout/erro de conexão e
        status transitório, e só se ainda couber no orçamento: se a
        primeira tentativa consumiu quase tudo esperando o PNCP, a falha
        vira PncpTransientError e a próxima invocação retoma o chunk.
        """
        last_error = None
        for attempt in range(1, PNCP_MAX_ATTEMPTS + 1):
            read_timeout = pncp_read_timeout(self._time_left())
            if read_timeout < 3:
                break
            try:
                resp = self.http_get(
                    url, params=params,
                    headers={"User-Agent": "LicitaRadar-Staging/1.0",
                             "Accept": "application/json"},
                    timeout=(min(PNCP_CONNECT_TIMEOUT, read_timeout), read_timeout),
                )
            except (requests.Timeout, requests.ConnectionError) as exc:
                last_error = f"{type(exc).__name__} após até {read_timeout:.0f}s"
                resp = None
            if resp is not None and resp.status_code not in PNCP_TRANSIENT_STATUS:
                return resp
            if resp is not None:
                last_error = f"status {resp.status_code}"
            # Só repete se, depois do backoff, ainda sobra tempo útil.
            if attempt < PNCP_MAX_ATTEMPTS and self._time_left() > PNCP_TIME_RESERVE + PNCP_RETRY_BACKOFF + 5:
                logger.warning(
                    "PNCP transitório em %s (%s); retry em %ss",
                    contexto, last_error, PNCP_RETRY_BACKOFF,
                )
                self.sleep(PNCP_RETRY_BACKOFF)
                continue
            break
        raise PncpTransientError(
            f"PNCP indisponível/lento em {contexto} ({last_error or 'sem tempo no chunk'}); "
            "repita a chamada para retomar"
        )

    def _ensure_schema(self, session):
        for stmt in DDL:
            session.execute(text(stmt))
        session.commit()

    def _get_state(self, session, reiniciar=False):
        row = session.execute(
            text("SELECT fase, janela_inicio, janela_fim, modalidade_idx, pagina, total_paginas "
                 "FROM carga_reduzida_estado WHERE id = 1")
        ).fetchone()
        hoje = datetime.now().date()
        if row is None or reiniciar or row[0] == "concluido":
            janela_inicio = hoje - timedelta(days=self.config.janela_dias - 1)
            session.execute(
                text("""
                    INSERT INTO carga_reduzida_estado
                        (id, fase, janela_inicio, janela_fim, modalidade_idx, pagina, total_paginas, atualizado_em)
                    VALUES (1, 'coleta', :ini, :fim, 0, 1, NULL, now())
                    ON CONFLICT (id) DO UPDATE SET
                        fase = 'coleta', janela_inicio = EXCLUDED.janela_inicio,
                        janela_fim = EXCLUDED.janela_fim, modalidade_idx = 0,
                        pagina = 1, total_paginas = NULL, atualizado_em = now()
                """),
                {"ini": janela_inicio, "fim": hoje},
            )
            session.commit()
            return {"fase": "coleta", "janela_inicio": janela_inicio, "janela_fim": hoje,
                    "modalidade_idx": 0, "pagina": 1, "total_paginas": None}
        return {"fase": row[0], "janela_inicio": row[1], "janela_fim": row[2],
                "modalidade_idx": row[3], "pagina": row[4], "total_paginas": row[5]}

    def _save_state(self, session, state):
        session.execute(
            text("""
                UPDATE carga_reduzida_estado SET fase = :fase,
                    modalidade_idx = :idx, pagina = :pagina,
                    total_paginas = :total, atualizado_em = now()
                WHERE id = 1
            """),
            {"fase": state["fase"], "idx": state["modalidade_idx"],
             "pagina": state["pagina"], "total": state["total_paginas"]},
        )
        session.commit()

    def _counts(self, session):
        row = session.execute(text("""
            SELECT
              (SELECT COUNT(*) FROM bronze_pncp_licitacoes),
              (SELECT COUNT(*) FROM bronze_pncp_itens),
              (SELECT COUNT(*) FROM silver_licitacoes),
              (SELECT COUNT(*) FROM silver_itens),
              (SELECT COUNT(*) FROM bronze_pncp_licitacoes WHERE status_itens = 'PENDING'),
              (SELECT COUNT(*) FROM bronze_pncp_licitacoes WHERE status_processamento = 'PENDING'),
              (SELECT COUNT(*) FROM bronze_pncp_itens WHERE status_processamento = 'PENDING'),
              (SELECT COUNT(*) FROM bronze_pncp_licitacoes b
                WHERE EXISTS (SELECT 1 FROM bronze_pncp_itens i
                              WHERE i.licitacao_identificador = b.identificador_pncp))
        """)).fetchone()
        keys = ["bronze_licitacoes", "bronze_itens", "silver_licitacoes", "silver_itens",
                "itens_pendentes_licitacoes", "silver_licitacoes_pendentes", "silver_itens_pendentes",
                "licitacoes_com_itens_coletados"]
        return dict(zip(keys, [int(v) for v in row]))

    # ---------- fase coleta ----------
    def _chunk_coleta(self, session, state):
        cfg = self.config
        processadas = 0
        paginas = 0
        counts = self._counts(session)
        retidas = counts["silver_licitacoes"] + counts["bronze_licitacoes"]
        if retidas >= cfg.max_licitacoes_retidas:
            state["fase"] = "itens"
            self._save_state(session, state)
            return {"processadas": 0, "paginas": 0, "motivo": "teto_de_retencao_atingido"}

        while paginas < cfg.paginas_por_invocacao and self._time_left() > 5:
            idx = state["modalidade_idx"]
            if idx >= len(cfg.modalidades):
                state["fase"] = "itens"
                break
            modalidade = cfg.modalidades[idx]
            params = {
                "dataInicial": state["janela_inicio"].strftime("%Y%m%d"),
                "dataFinal": state["janela_fim"].strftime("%Y%m%d"),
                "codigoModalidadeContratacao": modalidade,
                "pagina": state["pagina"],
                "tamanhoPagina": cfg.tamanho_pagina,
            }
            resp = self._pncp_get(
                PNCP_ATUALIZACAO_URL, params,
                f"atualizacao modalidade {modalidade} pagina {state['pagina']}",
            )
            if resp.status_code == 204:
                dados, total_paginas = [], state["pagina"]
            elif resp.status_code != 200:
                raise RuntimeError(f"PNCP atualizacao status {resp.status_code} modalidade {modalidade}")
            else:
                try:
                    body = resp.json()
                except ValueError as exc:
                    raise PncpTransientError(
                        f"PNCP atualizacao retornou corpo inválido (modalidade {modalidade}); "
                        "repita a chamada para retomar"
                    ) from exc
                dados = body.get("data", []) or []
                total_paginas = int(body.get("totalPaginas") or state["pagina"])
            state["total_paginas"] = total_paginas

            # Nunca passar do teto de retenção nem do teto da invocação.
            espaco = cfg.max_licitacoes_retidas - retidas
            dados = dados[: max(0, min(espaco, cfg.licitacoes_por_invocacao - processadas))]
            for item in dados:
                if not item.get("numeroControlePNCP") or not item.get("dataPublicacaoPncp"):
                    continue
                session.execute(text("""
                    INSERT INTO bronze_pncp_licitacoes
                        (identificador_pncp, data_publicacao, codigo_modalidade, payload,
                         status_processamento, status_itens)
                    VALUES (:id, :data_pub, :mod, CAST(:payload AS JSONB), 'PENDING', 'PENDING')
                    ON CONFLICT (identificador_pncp) DO UPDATE SET
                        payload = EXCLUDED.payload, data_publicacao = EXCLUDED.data_publicacao
                    WHERE bronze_pncp_licitacoes.payload::text != EXCLUDED.payload::text
                """), {
                    "id": item["numeroControlePNCP"],
                    "data_pub": item["dataPublicacaoPncp"],
                    "mod": modalidade,
                    "payload": json.dumps(item),
                })
                processadas += 1
                retidas += 1
            session.commit()
            paginas += 1
            self._chunk_progress = {"processadas": processadas, "paginas": paginas}

            nxt = advance_page_state(cfg.modalidades, idx, state["pagina"], total_paginas)
            if nxt is None or retidas >= cfg.max_licitacoes_retidas:
                state["fase"] = "itens"
                self._save_state(session, state)
                break
            state["modalidade_idx"], state["pagina"] = nxt
            self._save_state(session, state)
        return {"processadas": processadas, "paginas": paginas}

    # ---------- fase itens ----------
    def _chunk_itens(self, session, state):
        cfg = self.config
        lote = session.execute(text("""
            SELECT identificador_pncp, payload FROM bronze_pncp_licitacoes
            WHERE status_itens = 'PENDING' ORDER BY ingested_at, id LIMIT :limit
        """), {"limit": cfg.licitacoes_itens_por_invocacao}).fetchall()
        if not lote:
            state["fase"] = "silver"
            self._save_state(session, state)
            return {"licitacoes": 0, "itens": 0}

        licitacoes = itens = 0
        for identificador, payload in lote:
            if self._time_left() <= 5:
                break
            payload = payload or {}
            orgao = payload.get("orgaoEntidade") or {}
            cnpj, ano, seq = orgao.get("cnpj"), payload.get("anoCompra"), payload.get("sequencialCompra")
            if not all([cnpj, ano, seq]):
                session.execute(text(
                    "UPDATE bronze_pncp_licitacoes SET status_itens = 'SKIP' WHERE identificador_pncp = :id"
                ), {"id": identificador})
                session.commit()
                licitacoes += 1
                continue

            coletados = []
            pagina = 1
            while len(coletados) < cfg.itens_por_licitacao and self._time_left() > 5:
                resp = self._pncp_get(
                    PNCP_ITENS_URL.format(cnpj=cnpj, ano=ano, seq=seq),
                    {"pagina": pagina, "tamanhoPagina": 50},
                    f"itens de {identificador} pagina {pagina}",
                )
                if resp.status_code == 204:
                    break
                if resp.status_code != 200:
                    raise RuntimeError(f"PNCP itens status {resp.status_code} para {identificador}")
                try:
                    body = resp.json()
                except ValueError as exc:
                    raise PncpTransientError(
                        f"PNCP itens retornou corpo inválido para {identificador}; "
                        "repita a chamada para retomar"
                    ) from exc
                lista = body if isinstance(body, list) else (body.get("data") or [])
                if not lista:
                    break
                coletados.extend(lista[: cfg.itens_por_licitacao - len(coletados)])
                if len(lista) < 50:
                    break
                pagina += 1

            # Idempotente: substitui bronze de itens ainda não processados.
            session.execute(text(
                "DELETE FROM bronze_pncp_itens WHERE licitacao_identificador = :id "
                "AND status_processamento = 'PENDING'"
            ), {"id": identificador})
            for item in coletados:
                session.execute(text("""
                    INSERT INTO bronze_pncp_itens (licitacao_identificador, payload, status_processamento)
                    VALUES (:id, CAST(:payload AS JSONB), 'PENDING')
                """), {"id": identificador, "payload": json.dumps(item)})
            session.execute(text(
                "UPDATE bronze_pncp_licitacoes SET status_itens = 'COMPLETED' WHERE identificador_pncp = :id"
            ), {"id": identificador})
            session.commit()
            licitacoes += 1
            itens += len(coletados)
            self._chunk_progress = {"licitacoes": licitacoes, "itens": itens}

        restantes = self._counts(session)["itens_pendentes_licitacoes"]
        if restantes == 0:
            state["fase"] = "silver"
            self._save_state(session, state)
        return {"licitacoes": licitacoes, "itens": itens, "restantes": restantes}

    # ---------- concluir só com itens já coletados ----------
    def _descartar_sem_itens(self, session):
        """Descarta do bronze o que não tem itens coletados.

        Usado pelo modo ``concluir_com_itens``: as licitações ainda
        pendentes de itens (e as coletadas sem nenhum item) saem do
        staging em vez de ocuparem o Neon free esperando o PNCP. Só o
        bronze é removido — silver, acompanhamentos e análises já
        existentes não são tocados.
        """
        removidos = {}
        removidos["bronze_itens"] = session.execute(text("""
            DELETE FROM bronze_pncp_itens
            WHERE licitacao_identificador IN (
                SELECT identificador_pncp FROM bronze_pncp_licitacoes
                WHERE status_itens = 'PENDING'
            )
        """)).rowcount
        removidos["licitacoes_pendentes_itens"] = session.execute(text(
            "DELETE FROM bronze_pncp_licitacoes WHERE status_itens = 'PENDING'"
        )).rowcount
        removidos["licitacoes_sem_itens"] = session.execute(text("""
            DELETE FROM bronze_pncp_licitacoes b
            WHERE b.status_processamento = 'PENDING'
              AND NOT EXISTS (SELECT 1 FROM bronze_pncp_itens i
                              WHERE i.licitacao_identificador = b.identificador_pncp)
        """)).rowcount
        session.commit()
        return removidos

    # ---------- fase silver + expurgo ----------
    def _chunk_silver(self, session, state):
        from api.silver_processor import transformar_item, transformar_licitacao

        licitacoes = itens = 0
        pendentes = session.execute(text(
            "SELECT id, payload FROM bronze_pncp_licitacoes "
            "WHERE status_processamento = 'PENDING' ORDER BY id LIMIT :limit"
        ), {"limit": SILVER_LICITACOES_POR_INVOCACAO}).fetchall()
        for bronze_id, payload in pendentes:
            if not silver_pode_continuar(self._time_left()):
                break
            transformar_licitacao(session, bronze_id, payload)
            licitacoes += 1
            if licitacoes % SILVER_SUBLOTE_LICITACOES == 0:
                session.commit()
        session.commit()

        if silver_pode_continuar(self._time_left()):
            pendentes_itens = session.execute(text("""
                SELECT b.id, b.licitacao_identificador, b.payload FROM bronze_pncp_itens b
                WHERE b.status_processamento = 'PENDING'
                  AND EXISTS (SELECT 1 FROM silver_licitacoes s
                              WHERE s.identificador_pncp = b.licitacao_identificador)
                ORDER BY b.id LIMIT :limit
            """), {"limit": SILVER_ITENS_POR_INVOCACAO}).fetchall()
            for bronze_id, identificador, payload in pendentes_itens:
                if not silver_pode_continuar(self._time_left()):
                    break
                transformar_item(session, bronze_id, identificador, payload)
                itens += 1
                if itens % SILVER_SUBLOTE_ITENS == 0:
                    session.commit()
            session.commit()

        expurgo = self._expurgar(session)
        counts = self._counts(session)
        if (counts["silver_licitacoes_pendentes"] == 0
                and counts["silver_itens_pendentes"] == 0
                and counts["itens_pendentes_licitacoes"] == 0):
            state["fase"] = "concluido"
            self._save_state(session, state)
        return {"licitacoes": licitacoes, "itens": itens, "expurgo": expurgo}

    def _expurgar(self, session):
        """Bronze processado sai; silver é podado aos tetos (mais antigos)."""
        cfg = self.config
        removidos = {}
        removidos["bronze_itens"] = session.execute(text(
            "DELETE FROM bronze_pncp_itens WHERE status_processamento = 'PROCESSED'"
        )).rowcount
        removidos["bronze_licitacoes"] = session.execute(text(
            "DELETE FROM bronze_pncp_licitacoes WHERE status_processamento = 'PROCESSED' "
            "AND status_itens IN ('COMPLETED', 'SKIP')"
        )).rowcount
        session.commit()

        counts = self._counts(session)
        excesso_itens = excess_to_prune(counts["silver_itens"], cfg.max_itens_retidos)
        if excesso_itens:
            removidos["silver_itens"] = session.execute(text("""
                DELETE FROM silver_itens WHERE id IN (
                    SELECT i.id FROM silver_itens i
                    LEFT JOIN silver_licitacoes l ON l.identificador_pncp = i.licitacao_identificador
                    WHERE NOT EXISTS (SELECT 1 FROM acompanhamento a WHERE a.item_id = i.id)
                      AND NOT EXISTS (SELECT 1 FROM silver_analises s WHERE s.item_id = i.id)
                    ORDER BY l.data_encerramento ASC NULLS FIRST, i.id ASC
                    LIMIT :limit
                )
            """), {"limit": excesso_itens}).rowcount
            session.commit()

        counts = self._counts(session)
        excesso_licit = excess_to_prune(counts["silver_licitacoes"], cfg.max_licitacoes_retidas)
        if excesso_licit:
            removidos["silver_licitacoes"] = session.execute(text("""
                DELETE FROM silver_licitacoes WHERE identificador_pncp IN (
                    SELECT l.identificador_pncp FROM silver_licitacoes l
                    WHERE NOT EXISTS (SELECT 1 FROM silver_itens i
                                      WHERE i.licitacao_identificador = l.identificador_pncp)
                    ORDER BY l.data_encerramento ASC NULLS FIRST, l.data_publicacao ASC NULLS FIRST
                    LIMIT :limit
                )
            """), {"limit": excesso_licit}).rowcount
            session.commit()
        return removidos

    # ---------- entrada ----------
    def _limites(self):
        return {
            "modalidades": self.config.modalidades,
            "janela_dias": self.config.janela_dias,
            "max_licitacoes_retidas": self.config.max_licitacoes_retidas,
            "max_itens_retidos": self.config.max_itens_retidos,
        }

    def run_chunk(self, reiniciar=False, concluir_com_itens=False):
        self.deadline = time.monotonic() + self.config.orcamento_segundos
        self._chunk_progress = {}
        session = self.Session()
        state = fase = None
        try:
            self._ensure_schema(session)
            state = self._get_state(session, reiniciar=reiniciar)
            fase = state["fase"]
            if concluir_com_itens and fase != "concluido":
                # Concluir com o que já tem itens: descarta as pendentes
                # de itens do bronze e segue direto para o silver. As
                # chamadas seguintes (sem o parâmetro) continuam na fase
                # silver até drenar, porque não sobra pendente de itens.
                counts = self._counts(session)
                if not can_conclude_with_items(
                        fase, counts["licitacoes_com_itens_coletados"]):
                    return {
                        "status": "success",
                        "fase_executada": fase,
                        "proxima_fase": fase,
                        "concluido": False,
                        "resultado": {"motivo": "sem_itens_coletados_para_concluir"},
                        "contagens": counts,
                        "limites": self._limites(),
                        "proxima_chamada": "POST /api/staging/carga-reduzida",
                    }
                descarte = self._descartar_sem_itens(session)
                state["fase"] = "silver"
                self._save_state(session, state)
                resultado = self._chunk_silver(session, state)
                resultado = {"descarte_sem_itens": descarte, **resultado}
                fase = "concluir_com_itens"
            elif fase == "coleta":
                resultado = self._chunk_coleta(session, state)
            elif fase == "itens":
                resultado = self._chunk_itens(session, state)
            else:
                resultado = self._chunk_silver(session, state)
            counts = self._counts(session)
            concluido = state["fase"] == "concluido"
            return {
                "status": "success",
                "fase_executada": fase,
                "proxima_fase": state["fase"],
                "concluido": concluido,
                "resultado": resultado,
                "contagens": counts,
                "limites": self._limites(),
                "proxima_chamada": None if concluido else "POST /api/staging/carga-reduzida",
            }
        except PncpTransientError as exc:
            # Falha transitória do PNCP não é erro do chunk: o checkpoint
            # não avançou além do já gravado e repetir a chamada retoma.
            # Mesmo contrato de sucesso (repetir até concluido: true),
            # com status/retryable explícitos em vez de HTTP 500 genérico.
            session.rollback()
            logger.warning("Carga reduzida: %s", exc)
            return {
                "status": "transient_error",
                "retryable": True,
                "fase_executada": fase,
                "proxima_fase": state["fase"] if state else fase,
                "concluido": False,
                "resultado": {
                    **self._chunk_progress,
                    "erro_transitorio": str(exc),
                },
                "contagens": self._counts(session),
                "limites": self._limites(),
                "proxima_chamada": "POST /api/staging/carga-reduzida",
            }
        finally:
            session.close()
            self.engine.dispose()
