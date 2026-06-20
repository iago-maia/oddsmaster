# BetExplorer Football Scraper

Projeto simples em Python para coletar jogos, resultados e odds do BetExplorer
em CSVs por temporada, e visualizar os dados em um dashboard Streamlit.

## Instalar

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

Playwright so e usado como fallback opcional. Se quiser habilitar esse fallback:

```bash
python -m playwright install chromium
```

## Executar o scraper

Exemplo para Brasil - Serie B, temporada atual e 3 anteriores:

```bash
python scraper.py --league-url https://www.betexplorer.com/football/brazil/serie-b/results/ --country Brazil --league "Serie B" --previous-seasons 3 --use-cache
```

Os arquivos finais ficam em:

```text
csvs/
```

O padrao do nome e `betexplorer_{country}_{league}_{season}.csv`.

Para testar com poucos jogos:

```bash
python scraper.py --league-url https://www.betexplorer.com/football/brazil/serie-b/results/ --country Brazil --league "Serie B" --previous-seasons 3 --max-matches 5 --use-cache
```

Para permitir o fallback com Playwright:

```bash
python scraper.py --league-url https://www.betexplorer.com/football/brazil/serie-b/results/ --country Brazil --league "Serie B" --previous-seasons 3 --use-cache --playwright-fallback
```

## Abrir o dashboard

```bash
streamlit run dashboard.py
```

No Windows, tambem pode abrir com dois cliques em:

```text
run_dashboard.bat
```

## Atualizar CSVs pelo dashboard

1. Abra o dashboard.
2. Entre na pagina `Update CSVs` no menu lateral do Streamlit.
3. Selecione a liga e as temporadas desejadas.
4. Clique em `Update selected CSVs`.

Regras da atualizacao:

- Se o CSV da temporada nao existir, a temporada inteira e coletada.
- Se o CSV ja existir e for temporada atual, so jogos novos ou incompletos sao atualizados.
- Se o CSV ja existir e for temporada passada, ele e pulado por padrao.
- Para reprocessar temporadas passadas existentes, marque `Reprocess existing past seasons`.

## Adicionar novas ligas

Na pagina `Update CSVs`, use o formulario `Add or update league`.

Formato dos links:

```text
2026, https://www.betexplorer.com/football/brazil/serie-b/results/
2025, https://www.betexplorer.com/football/brazil/serie-b-superbet-2025/
2024, https://www.betexplorer.com/football/brazil/serie-b-2024/
```

## Observacoes

- Nao usa banco de dados.
- Nao usa SQL.
- Gera um CSV por temporada em `csvs/`.
- Cada jogo fica em apenas uma linha.
- Odds sao escolhidas por mercado: Bet365 primeiro; se ausente, menor margem.
- Over/Under coleta apenas a linha 2.5.
- Asian Handicap nao e coletado nesta fase.
- O scraper registra nos logs quais endpoints internos foram usados e quando tentou fallback.
