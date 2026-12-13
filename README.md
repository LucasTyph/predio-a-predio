# Prédio a Prédio

Histórico de vendas residenciais da cidade de São Paulo, edifício por edifício. Busque um endereço ou clique no mapa para ver cada venda registrada no ITBI desde 2005, quanto foi pago e como o R$/m² mudou.

Fontes: guias de ITBI pagas (Secretaria Municipal da Fazenda), lotes, quadras, ruas, distritos e metrô do GeoSampa, e IPCA do Banco Central.

Site: https://lucastyph.github.io/predio-a-predio/

## In English

**Prédio a Prédio** ("building by building") is a map of every residential sale recorded in the city of São Paulo since 2005, grouped by building. Search an address or click a building to see each sale: what was paid, the price per m² over time, and resales of the same apartment adjusted for inflation.

- **Data:** São Paulo's real estate transfer tax records (*ITBI*, about 2 million residential sales), parcel and block geometry from the city's GeoSampa portal, and the IPCA inflation index from Brazil's Central Bank. All sources are public; the records contain no buyer or seller names.
- **How it works:** Python scripts in `pipeline/` download the sources, group sales into buildings by address, and produce a static site. The map is a vector tile archive (PMTiles, built with tippecanoe), so browsers only download the visible area. No server or database is needed.
- **Updates:** a daily GitHub Actions check looks for new spreadsheets on the city's page and, when there is one, rebuilds everything and deploys it to GitHub Pages (there is also a full rebuild on the 10th of each month). No data is stored in the repository.
- **Run locally:** `pip install -r requirements.txt`, then `python -I pipeline/atualizar.py --pages` and `python -I pipeline/serve.py` (http://localhost:8765). The tile step needs tippecanoe 2.x.

Prices use the value declared on the tax form and the floor area from the property tax (IPTU) register, which includes a share of common areas, so price per m² runs lower than in listings. The rest of this README, the code comments and the site are in Portuguese.

## Atualização automática

O workflow [`.github/workflows/checar.yml`](.github/workflows/checar.yml) roda todo dia e compara os links de planilhas da página da Fazenda com `data/fontes.json` do site publicado. Quando aparece planilha nova, ele dispara a atualização completa. Ele também reativa os agendamentos, que o GitHub desliga depois de 60 dias sem commits.

O workflow [`.github/workflows/atualizar.yml`](.github/workflows/atualizar.yml) faz a atualização completa: quando a checagem pede, todo dia 10 (como garantia) e a cada push que mexe no site ou no pipeline. Ele baixa tudo de novo, processa e publica no GitHub Pages. Para rodar na hora: aba **Actions** → **Atualizar dados e publicar** → **Run workflow**.

Nenhum dado fica no repositório: as fontes somam uns 900 MB e o site gerado uns 140 MB, então o Actions recria tudo a cada execução (cerca de 25 minutos).

## Rodar localmente

```bash
pip install -r requirements.txt
python -I pipeline/atualizar.py --pages   # baixa as fontes e monta site/ e dist/
python -I pipeline/serve.py                # http://localhost:8765
```

O passo dos tiles precisa do [tippecanoe](https://github.com/felt/tippecanoe) 2.x (`apt install tippecanoe` no Ubuntu). No Windows ele roda pelo WSL: extraia o pacote sem precisar de root (`apt-get download tippecanoe && dpkg -x tippecanoe_*.deb ~/tippe`) e aponte o pipeline para ele:

```powershell
$env:TIPPECANOE_PREFIX = "wsl.exe -d Ubuntu-24.04 -- /home/<usuario>/tippe/usr/bin/"
```

Passos do pipeline, na ordem (`atualizar.py` chama todos):

| Script | O que faz |
|---|---|
| `download_itbi.py` | Lê a página de transparência da Fazenda e baixa todas as planilhas de ITBI |
| `download_ipca.py` | Série mensal do IPCA (BCB/SGS 433) |
| `download_lotes.py` | Lotes fiscais do GeoSampa, um CSV por setor fiscal (WFS) |
| `download_base.py` | Quadras, ruas, distritos e metrô do GeoSampa |
| `parse_itbi.py` | Junta as planilhas numa tabela só (`data/interim/itbi.parquet`) |
| `build_site_data.py` | Agrupa as vendas por edifício: `site/data/setor/` (vendas), `site/data/busca/` (índice de busca) e as camadas do mapa em `data/tiles_src/` |
| `build_tiles.py` | Gera o mapa em tiles vetoriais (`site/tiles/mapa.pmtiles`) com o tippecanoe |
| `build_og.py` | Gera a imagem de prévia para links compartilhados (`site/og.jpg`) |
| `build_pages.py` | Monta `dist/` para o GitHub Pages |

Fora dessa sequência, `checar_fontes.py` compara as planilhas da página da Fazenda com as do site publicado; é o que a checagem diária usa.

`site/index.html` é a página inteira (mapa em MapLibre, sem servidor); `build_pages.py` acrescenta o esqueleto HTML.

## O que o navegador baixa

- **Mapa:** `tiles/mapa.pmtiles` (~70 MB) fica inteiro no servidor, mas o navegador pede só os tiles da área visível, com requisições HTTP Range. Abrir no Tatuapé baixa uns 300 KB de tiles; a cidade inteira, uns 1–2 MB.
- **Vendas:** um arquivo por setor fiscal (`data/setor/XXX.json.gz`, 50–900 KB), baixado só ao abrir um prédio daquele setor.
- **Busca:** o índice é dividido pelas 2 ou 3 primeiras letras de cada palavra do endereço, do nome do prédio e do bairro (`data/busca/XX.json.gz`). Cada busca baixa só o arquivo da palavra mais longa digitada, em geral 20–150 KB.

## Como as vendas viram "edifícios"

- Cada linha do ITBI tem o SQL do imóvel (setor, quadra, lote, dígito). As unidades de um condomínio têm SQLs diferentes, mas compartilham o endereço.
- O edifício é o par logradouro + número dentro da quadra fiscal. Isso também agrupa as vendas na planta, feitas no SQL do terreno antes da individualização.
- A posição vem do lote do GeoSampa com o mesmo número na mesma quadra (preferindo o lote de condomínio). Casas sem número casado usam o próprio SQL. O que sobra fica no centro da quadra e aparece como "posição aproximada" (cerca de 4%).
- A unidade é identificada pelo SQL, não pelo complemento, que muda de grafia entre as guias ("3VG", "3VGS") e se repete entre torres. Exceção: terrenos em que vários apartamentos ainda dividem o SQL antigo, onde a chave é SQL + número do apartamento.
- Quando um endereço tem várias torres ou prédios com nomes diferentes, o título é o nome do condomínio (se as guias o citarem) ou o próprio endereço, e cada unidade mostra a sua torre.
- Nas revendas, se a mesma unidade tem mais de uma escritura no mesmo dia, vale a de maior valor.

## O que o site mostra

- **Mapa:** a cor das quadras e dos pontos pode mostrar o R$/m² mediano (3 anos), a variação real do R$/m² em 5 anos, as vendas por ano, a % de vendas financiadas ou o ano de construção. Os pontos podem ser filtrados por tipo (apartamento ou casa), ano de construção e vendas recentes. Os indicadores são calculados em `build_site_data.py` e vão como atributos nos tiles; as faixas de cor ficam em `meta.json`.
- **Ficha do prédio:** gráfico do R$/m² (nominal ou corrigido pelo IPCA), todas as transações e as **revendas da mesma unidade** (mesmo cadastro de IPTU comprado e vendido de novo, com a variação acima da inflação). Compras na planta entram quando o número do apartamento e o bloco identificam uma única unidade. O cálculo das revendas é feito no navegador, a partir do arquivo do setor.
- **Links:** cada prédio tem um endereço próprio (`#ed-setor-id`), com ID derivado do endereço, que não muda entre atualizações. O botão "Copiar link" copia esse endereço; no celular ele abre o menu de compartilhar.
- **Prévia ao compartilhar:** `build_pages.py` põe as tags Open Graph no `<head>` com a imagem `og.jpg`. O endereço público vem de `SITE_URL`, que o workflow preenche. O WhatsApp só vê a página inicial (a parte depois do `#` não chega ao servidor), então a prévia é a mesma para qualquer prédio.

## Filtros de preço

Gráficos e medianas usam só compra e venda do imóvel inteiro (proporção ≥ 99%), com área construída de pelo menos 15 m², valor de pelo menos R$ 5 mil e R$/m² entre 200 e 80 mil. A área é a do IPTU, que em apartamentos inclui a fração das áreas comuns, então o R$/m² fica abaixo do de anúncios.

Também ficam de fora as vendas com "valor baixo", em geral escrituras passadas anos depois pelo preço do contrato na planta: menos de 70% do valor venal de referência da época e 40% ou mais abaixo do que as vendas mais caras do mesmo endereço, naqueles anos, pagaram em relação a essa referência. A regra (`marca_baixas` em `build_site_data.py`) ignora endereços com menos de 5 vendas e aqueles em que marcaria mais de 40% delas.
