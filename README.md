# agy-usage

Script local para analisar consumo de tokens e sessões do Antigravity CLI a partir dos `transcript.jsonl` em `~/.gemini/antigravity-cli/brain/`.

## O que gera

- **Resumo no terminal:** totais, cache hit rate, quebra **Revisão de PR vs Implementação**, progressão diária e consumo ao longo do dia (`00h–23h`).
- **Gráfico principal PNG:** progressão diária + acumulado + perfil horário.
- **Modo `--by-pr`:** ranking Top 10 PRs (com quebra Implementação vs Revisão) e Top 10 Issues, buscando títulos reais via `gh` CLI quando disponível, além de gerar o gráfico `*_pr_issues.png`.

## Uso

Requer apenas [uv](https://docs.astral.sh/uv/) (dependências declaradas via PEP 723):

```bash
# Todo o histórico + gráfico PNG (antigravity_usage.png)
./agy_usage.py

# Últimos 14 dias
./agy_usage.py --days 14 --out ultimos_14d.png

# Período específico, apenas terminal (sem PNG)
./agy_usage.py --since 2026-12-01 --until 2026-12-21 --no-chart

# Incluir ranking + gráfico por PR e Issue (rodando dentro de um repo git ou passando --repo)
./agy_usage.py --by-pr --repo owner/repo

# Sem consultar gh CLI (exibe apenas números #NNN)
./agy_usage.py --by-pr --no-gh
```
