"""Testes puros da carga reduzida: limites, chunking e retenção.

Sem rede e sem banco: só configuração e funções puras.
Rodar: python -m pytest tests/test_staging_load.py
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from api.staging_load import (  # noqa: E402
    HARD_CAPS,
    StagingLoadConfig,
    advance_page_state,
    excess_to_prune,
    parse_modalidades,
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
