# Carga reduzida de staging (Vercel + Neon free)

O pipeline completo continua na Hetzner. No Vercel, o staging usa carga
reduzida e manual: cada invocação processa um chunk, salva checkpoint e
retorna progresso. Repita a chamada até `concluido: true`.

## Limites padrão (tetos rígidos entre parênteses)

- Modalidades: 6 (pregão eletrônico) e 8 (dispensa) — máx. 4 modalidades
- Janela: 2 dias — máx. 7
- Coleta: 2 páginas/invocação (100 licitações) — máx. 5 páginas
- Itens: 10 licitações/invocação, 50 itens/licitação — máx. 25 e 100
- Retenção: 1.000 licitações e 5.000 itens no silver — máx. 5.000/20.000
- Orçamento de tempo: 40s/invocação — máx. 50s
- Bronze processado é expurgado; silver excedente é podado (mais antigos
  primeiro, preservando itens acompanhados/analisados)

Estimativa de armazenamento nos padrões: poucos MB (silver enxuto +
bronze transitório de no máximo um chunk), bem abaixo do Neon free.

## Variáveis de ambiente (só Preview/staging do projeto Vercel)

- `DATABASE_URL` — Neon `licita-staging`, URL pooled (`-pooler`)
- `CRON_SECRET` — segredo próprio do staging
- `LICITARADAR_STAGING_LOAD=1` — NullPool + notificações desligadas
- Opcionais: `STAGING_LOAD_MODALIDADES`, `STAGING_LOAD_JANELA_DIAS`,
  `STAGING_LOAD_PAGINAS_POR_INVOCACAO`, `STAGING_LOAD_LICITACOES_ITENS`,
  `STAGING_LOAD_ITENS_POR_LICITACAO`, `STAGING_LOAD_MAX_LICITACOES`,
  `STAGING_LOAD_MAX_ITENS`, `STAGING_LOAD_ORCAMENTO_SEGUNDOS`
- Não configurar `MAIL_*` no staging (e-mail desligado por padrão)

## Antes da primeira carga

Rodar `sql/licita-staging-carga-reduzida.sql` no SQL Editor do Neon
(banco `licita-staging`). Idempotente.

## Disparo manual

```bash
curl -X POST "https://<deployment-staging>/api/staging/carga-reduzida" \
  -H "Authorization: Bearer $CRON_SECRET"
# nova janela do zero:
curl -X POST "https://<deployment-staging>/api/staging/carga-reduzida?reiniciar=1" \
  -H "Authorization: Bearer $CRON_SECRET"
```

Resposta traz `fase_executada`, `proxima_fase`, `concluido`, contagens e
limites. Fases: `coleta` → `itens` → `silver` → `concluido`.

As chamadas ao PNCP usam timeout de leitura de até 30s, limitado pelo
tempo restante do orçamento do chunk, com um retry curto para
timeout/erro transitório quando ainda cabe no orçamento. Se o PNCP
continuar lento/indisponível, a resposta vem com
`status: "transient_error"` e `retryable: true` (sem avançar o
checkpoint além do já gravado): basta repetir a chamada.

A fase silver processa no máximo 50 licitações e 200 itens por
invocação, com commit a cada sub-lote (10 licitações / 50 itens) e
checagem do orçamento dentro dos loops: o progresso parcial persiste
mesmo se a invocação for interrompida, sem depender de elevar o
`maxDuration` da function.

## Concluir só com os itens já coletados

Se o PNCP estiver lento na fase de itens, dá para encerrar a carga com
as licitações cujos itens já foram coletados:

```bash
curl -X POST "https://<deployment-staging>/api/staging/carga-reduzida?concluir_com_itens=1" \
  -H "Authorization: Bearer $CRON_SECRET"
# depois, repetir a chamada normal até concluido: true
curl -X POST "https://<deployment-staging>/api/staging/carga-reduzida" \
  -H "Authorization: Bearer $CRON_SECRET"
```

A chamada com `concluir_com_itens=1` descarta do bronze as licitações
ainda pendentes de itens (e as coletadas sem nenhum item), vai direto
para a fase silver e processa só as que têm itens; o bronze processado
é expurgado como de costume e o checkpoint termina em `concluido`.
Silver, acompanhamentos e análises já existentes não são tocados. Se
nenhuma licitação tiver itens coletados, nada é descartado e a resposta
traz `motivo: "sem_itens_coletados_para_concluir"`.
