"""Testes puros da carga reduzida: limites, chunking e retenção.

Sem rede e sem banco: só configuração e funções puras.
Rodar: python -m pytest tests/test_staging_load.py
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import time  # noqa: E402

import requests  # noqa: E402

from api.staging_load import (  # noqa: E402
    HARD_CAPS,
    PncpTransientError,
    StagingLoadConfig,
    StagingLoader,
    advance_page_state,
    can_conclude_with_items,
    excess_to_prune,
    parse_modalidades,
    SILVER_ITENS_POR_INVOCACAO,
    SILVER_LICITACOES_POR_INVOCACAO,
    SILVER_SUBLOTE_ITENS,
    SILVER_SUBLOTE_LICITACOES,
    pncp_read_timeout,
    silver_pode_continuar,
)


def test_defaults_seguros_neon_free():
    cfg = StagingLoadConfig.from_env_and_params({})
    assert cfg.modalidades == [6, 8]
    assert cfg.janela_dias == 2
    assert cfg.paginas_por_invocacao == 2
    assert cfg.licitacoes_itens_por_invocacao == 10
    assert cfg.itens_por_licitacao == 50
    assert cfg.max_licitacoes_retidas == 1000
    assert cfg.max_itens_retidos == 5000
    assert cfg.orcamento_segundos == 40


def test_params_nao_passam_dos_tetos_rigidos():
    cfg = StagingLoadConfig.from_env_and_params({
        "modalidades": "1,2,3,4,5,6",
        "janela_dias": 365,
        "paginas": 999,
        "licitacoes_itens": 999,
        "itens_por_licitacao": 9999,
        "max_licitacoes": 10 ** 9,
        "max_itens": 10 ** 9,
        "orcamento_segundos": 3600,
    })
    assert len(cfg.modalidades) == HARD_CAPS["modalidades"]
    assert cfg.janela_dias == HARD_CAPS["janela_dias"]
    assert cfg.paginas_por_invocacao == HARD_CAPS["paginas_por_invocacao"]
    assert cfg.licitacoes_itens_por_invocacao == HARD_CAPS["licitacoes_itens_por_invocacao"]
    assert cfg.itens_por_licitacao == HARD_CAPS["itens_por_licitacao"]
    assert cfg.max_licitacoes_retidas == HARD_CAPS["max_licitacoes_retidas"]
    assert cfg.max_itens_retidos == HARD_CAPS["max_itens_retidos"]
    assert cfg.orcamento_segundos == HARD_CAPS["orcamento_segundos"]
    assert cfg.licitacoes_por_invocacao <= HARD_CAPS["licitacoes_por_invocacao"]


def test_parse_modalidades():
    assert parse_modalidades("6,8") == [6, 8]
    assert parse_modalidades([8, 8, 6]) == [8, 6]
    assert parse_modalidades("99,abc,0") == [6, 8]
    assert parse_modalidades(None) == [6, 8]


def test_avanco_de_paginas_e_modalidades():
    mods = [6, 8]
    assert advance_page_state(mods, 0, 1, 3) == (0, 2)
    assert advance_page_state(mods, 0, 3, 3) == (1, 1)
    assert advance_page_state(mods, 1, 2, 2) is None


def test_excesso_para_poda():
    assert excess_to_prune(1200, 1000) == 200
    assert excess_to_prune(1000, 1000) == 0
    assert excess_to_prune(10, 1000) == 0


def test_timeout_pncp_respeita_orcamento_do_chunk():
    # Orçamento padrão de 40s recém-iniciado: teto de leitura de 30s.
    assert pncp_read_timeout(40) == 30
    # Chunk já consumido: só o que resta, menos a reserva de gravação.
    assert pncp_read_timeout(20) == 17
    assert pncp_read_timeout(3) == 0
    assert pncp_read_timeout(0) == 0


class _Resp:
    def __init__(self, status_code):
        self.status_code = status_code


def _loader(http_get, orcamento=40):
    loader = StagingLoader.__new__(StagingLoader)
    loader.config = StagingLoadConfig(orcamento_segundos=orcamento)
    loader.http_get = http_get
    loader.sleep = lambda _s: None
    loader.deadline = time.monotonic() + orcamento
    loader._chunk_progress = {}
    return loader


def test_pncp_get_usa_timeout_longo_e_retry_transitorio():
    chamadas = []

    def http_get(url, params=None, headers=None, timeout=None):
        chamadas.append(timeout)
        if len(chamadas) == 1:
            raise requests.ConnectTimeout("lento")
        return _Resp(200)

    resp = _loader(http_get)._pncp_get("https://pncp.gov.br/x", {}, "teste")
    assert resp.status_code == 200
    assert len(chamadas) == 2
    # (connect, read): leitura de até 30s, não mais o teto antigo de 15s.
    assert chamadas[0][1] > 15
    assert chamadas[0][1] <= 30


def test_pncp_get_status_transitorio_vira_erro_retryable():
    loader = _loader(lambda *a, **k: _Resp(503))
    try:
        loader._pncp_get("https://pncp.gov.br/x", {}, "teste")
        raise AssertionError("deveria ter levantado PncpTransientError")
    except PncpTransientError as exc:
        assert "repita a chamada" in str(exc)


def test_pncp_get_sem_retry_quando_orcamento_acabou():
    chamadas = []

    def http_get(url, params=None, headers=None, timeout=None):
        chamadas.append(timeout)
        raise requests.ReadTimeout("lento")

    # Restam ~7s: uma tentativa curta e nada de retry estourando o chunk.
    loader = _loader(http_get, orcamento=7)
    try:
        loader._pncp_get("https://pncp.gov.br/x", {}, "teste")
        raise AssertionError("deveria ter levantado PncpTransientError")
    except PncpTransientError:
        pass
    assert len(chamadas) == 1
    assert chamadas[0][1] <= 4


def test_concluir_com_itens_exige_itens_coletados():
    # Com itens coletados, dá para concluir a partir de qualquer fase.
    assert can_conclude_with_items("itens", 198)
    assert can_conclude_with_items("coleta", 1)
    assert can_conclude_with_items("silver", 10)
    # Sem nenhum item coletado, não descarta nada (não esvazia o staging).
    assert not can_conclude_with_items("itens", 0)
    assert not can_conclude_with_items("coleta", 0)
    # Já concluído: nada a fazer.
    assert not can_conclude_with_items("concluido", 198)


def test_silver_lote_pequeno_e_deadline():
    # Lote por invocação bem menor que o antigo (200/1.000), com
    # sub-lotes para commit parcial dentro do maxDuration de 60s.
    assert SILVER_LICITACOES_POR_INVOCACAO <= 50
    assert SILVER_ITENS_POR_INVOCACAO <= 200
    assert SILVER_SUBLOTE_LICITACOES < SILVER_LICITACOES_POR_INVOCACAO
    assert SILVER_SUBLOTE_ITENS < SILVER_ITENS_POR_INVOCACAO
    # Deadline: só continua com folga acima da reserva.
    assert silver_pode_continuar(30)
    assert not silver_pode_continuar(5)
    assert not silver_pode_continuar(0)
    assert not silver_pode_continuar(-10)
