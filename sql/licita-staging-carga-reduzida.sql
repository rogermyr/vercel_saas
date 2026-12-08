-- Ajuste do schema do Neon licita-staging para a carga reduzida do worker
-- (rogermyr/vercel_saas). Rodar uma vez no SQL Editor do Neon, no banco
-- licita-staging. Idempotente: pode rodar de novo sem efeito colateral.
-- Não apaga dados existentes.

-- Bronze (transitório: a carga reduzida expurga o processado)
CREATE TABLE IF NOT EXISTS bronze_pncp_licitacoes (
  id SERIAL PRIMARY KEY,
  identificador_pncp VARCHAR UNIQUE NOT NULL,
  data_publicacao TIMESTAMP NOT NULL,
  codigo_modalidade INTEGER NOT NULL,
  payload JSONB NOT NULL,
  status_processamento VARCHAR DEFAULT 'PENDING',
  status_itens VARCHAR DEFAULT 'PENDING',
  ingested_at TIMESTAMP DEFAULT now()
);
ALTER TABLE bronze_pncp_licitacoes
  ADD COLUMN IF NOT EXISTS status_itens VARCHAR DEFAULT 'PENDING';
CREATE INDEX IF NOT EXISTS idx_bronze_licit_status
  ON bronze_pncp_licitacoes (status_processamento, status_itens);

CREATE TABLE IF NOT EXISTS bronze_pncp_itens (
  id SERIAL PRIMARY KEY,
  licitacao_identificador VARCHAR,
  payload JSONB NOT NULL,
  status_processamento VARCHAR DEFAULT 'PENDING',
  ingested_at TIMESTAMP DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_bronze_itens_status
  ON bronze_pncp_itens (status_processamento, licitacao_identificador);

CREATE TABLE IF NOT EXISTS progresso_coleta (
  codigo_modalidade INTEGER PRIMARY KEY,
  ultima_data_publicacao TIMESTAMP,
  data_atualizacao TIMESTAMP DEFAULT now()
);

-- Checkpoint da carga reduzida (um chunk por invocação)
CREATE TABLE IF NOT EXISTS carga_reduzida_estado (
  id INTEGER PRIMARY KEY,
  fase VARCHAR NOT NULL DEFAULT 'coleta',
  janela_inicio DATE,
  janela_fim DATE,
  modalidade_idx INTEGER NOT NULL DEFAULT 0,
  pagina INTEGER NOT NULL DEFAULT 1,
  total_paginas INTEGER,
  atualizado_em TIMESTAMP DEFAULT now()
);

-- Colunas que o silver_processor grava e o schema mínimo de staging não tinha
ALTER TABLE silver_licitacoes ADD COLUMN IF NOT EXISTS orgao_cnpj VARCHAR;
ALTER TABLE silver_licitacoes ADD COLUMN IF NOT EXISTS valor_total_estimado DOUBLE PRECISION;
ALTER TABLE silver_licitacoes ADD COLUMN IF NOT EXISTS valor_total_homologado DOUBLE PRECISION;
ALTER TABLE silver_licitacoes ADD COLUMN IF NOT EXISTS link_sistema_origem VARCHAR;

ALTER TABLE silver_itens ADD COLUMN IF NOT EXISTS numero_item INTEGER;
ALTER TABLE silver_itens ADD COLUMN IF NOT EXISTS valor_total_estimado DOUBLE PRECISION;
ALTER TABLE silver_itens ADD COLUMN IF NOT EXISTS unidade_medida VARCHAR(50);
ALTER TABLE silver_itens ADD COLUMN IF NOT EXISTS situacao_item_nome VARCHAR;
ALTER TABLE silver_itens ADD COLUMN IF NOT EXISTS categoria_item_nome VARCHAR;

-- Constraint usada pelo ON CONFLICT (licitacao_identificador, numero_item).
-- Se já existirem duplicatas com o mesmo numero_item, este índice falha:
-- nesse caso apague as duplicatas de teste antes de rodar de novo.
CREATE UNIQUE INDEX IF NOT EXISTS uq_silver_itens_licit_numero
  ON silver_itens (licitacao_identificador, numero_item);

-- Conferência rápida de volume (Neon free): rode quando quiser.
-- SELECT 'silver_licitacoes' AS tabela, COUNT(*) FROM silver_licitacoes
-- UNION ALL SELECT 'silver_itens', COUNT(*) FROM silver_itens
-- UNION ALL SELECT 'bronze_pncp_licitacoes', COUNT(*) FROM bronze_pncp_licitacoes
-- UNION ALL SELECT 'bronze_pncp_itens', COUNT(*) FROM bronze_pncp_itens;
