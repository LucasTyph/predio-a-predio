"""Monta os arquivos de dados do site a partir do ITBI (data/interim/itbi.parquet),
dos lotes fiscais (data/raw/geo/lotes) e das camadas base (data/raw/geo/base).

Saída em site/data/:
  setor/<SSS>.json.gz   edifícios do setor fiscal com polígono, resumo e todas as vendas
  busca.json.gz         índice de busca (endereço, nome do edifício, bairro, coordenadas)
  quadras.json.gz       quadras fiscais com o R$/m² mediano recente (mapa coroplético)
  ruas.json.gz          eixos de logradouros (rótulos das ruas)
  distritos.json.gz     distritos, metrô e trem
  meta.json             IPCA mensal, legendas de códigos e data de atualização

"Edifício" = endereço (logradouro + número) dentro de uma quadra fiscal. As unidades de um
condomínio compartilham esse endereço, então todas as vendas do prédio caem no mesmo grupo,
inclusive as vendas na planta feitas antes da individualização (registradas no SQL do terreno).

Uso: python -I pipeline/build_site_data.py
"""
import difflib
import gzip
import json
import math
import re
import unicodedata
import zlib
from collections import Counter
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
from shapely.geometry import shape

ROOT = Path(__file__).resolve().parent.parent
INTERIM = ROOT / "data" / "interim"
LOTES = ROOT / "data" / "raw" / "geo" / "lotes"
BASE = ROOT / "data" / "raw" / "geo" / "base"
VENDOR = ROOT / "data" / "raw" / "vendor"
OUT = ROOT / "site" / "data"
TILES_SRC = ROOT / "data" / "tiles_src"

USOS_RESIDENCIAIS = {10, 12, 13, 14, 20, 21, 22, 25}
APTO_RE = re.compile(r"\b(AP|APT|APTO|APART|APARTAMENTO|UNID|UN|CJ|FLAT|STUDIO|ST)\b\.?\s*\d", re.I)


def gz_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    data = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    with gzip.open(path, "wb", compresslevel=9) as fh:
        fh.write(data)
    return len(data)


def norm_logr(s):
    s = (s or "").upper().strip()
    s = re.sub(r"[^A-Z0-9À-Ü ]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def fmt_num(n):
    if n is None or (isinstance(n, float) and math.isnan(n)):
        return ""
    n = int(n)
    # 0 e 99999 são usados nas guias para "sem número"
    return "" if n in (0, 99999) else str(n)


def cod(s):
    m = re.match(r"\s*(\d+)\.", s or "")
    return int(m[1]) if m else 0


def round_coord(v):
    return round(float(v), 6)


# ---------------------------------------------------------------- ITBI
def carrega_itbi():
    df = pd.read_parquet(INTERIM / "itbi.parquet")
    garagens = nomes_garagens(df)
    planta = (df["uso"] == 0) & df["complemento"].str.contains(APTO_RE, regex=True)
    df = df[df["uso"].isin(USOS_RESIDENCIAIS) | planta].copy()
    df["planta"] = planta[df.index]
    df = df[df["data"].notna() & df["valor"].notna() & (df["data"] >= "2005-01-01") & (df["data"] <= pd.Timestamp.today())]
    df["setor"] = df["sql"].str[:3]
    df["quadra"] = df["sql"].str[3:6]
    df["lote"] = df["sql"].str[6:10]
    df["num"] = df["numero"].map(fmt_num)
    df["logr_n"] = df["logradouro"].map(norm_logr)
    df["nat"] = df["natureza"].map(cod)
    df["fin"] = df["financiamento"].map(cod)
    df["ano"] = df["data"].dt.year
    # Venda "limpa" para estatística de preço: compra e venda do imóvel inteiro, com área.
    ok = (
        (df["nat"] == 1) & (df["proporcao"].fillna(0) >= 99) & (df["area_construida"].fillna(0) >= 15)
        & (df["valor"] >= 5000) & ~df["planta"]
    )
    m2 = df["valor"] / df["area_construida"]
    ok &= m2.between(200, 80000)
    df["m2"] = np.where(ok, m2, np.nan)
    return df, garagens


# ---------------------------------------------------------------- lotes
def carrega_lotes(setor):
    p = LOTES / f"{setor}.csv"
    if not p.exists():
        return pd.DataFrame()
    lt = pd.read_csv(p, dtype=str, keep_default_na=False)
    lt["num"] = lt["numero"].str.extract(r"(\d+)", expand=False).fillna("").str.lstrip("0")
    lt["logr_n"] = lt["logradouro"].map(norm_logr)
    return lt


def parse_poly(s):
    if not s:
        return None
    pts = []
    for pair in s.split(";"):
        x, y = pair.split(",")
        pts.append([round(float(x), 6), round(float(y), 6)])
    return pts


# ---------------------------------------------------------------- quadras
def carrega_quadras():
    with open(BASE / "quadra_fiscal.geojson", encoding="utf-8") as fh:
        gj = json.load(fh)
    cent = {}
    for f in gj["features"]:
        p = f["properties"]
        g = f["geometry"]
        ring = g["coordinates"][0] if g["type"] == "Polygon" else g["coordinates"][0][0]
        xs = [c[0] for c in ring]
        ys = [c[1] for c in ring]
        cent[(p["cd_setor_fiscal"], p["cd_quadra_fiscal"])] = (sum(ys) / len(ys), sum(xs) / len(xs))
    return gj, cent


def localiza(grupo_setor, lotes, quadra_cent):
    """Para cada edifício do setor, encontra o lote no GeoSampa.

    Ordem: (1) lote de condomínio/lote com mesmo número na quadra e mesmo logradouro;
    (2) mesmo número na quadra; (3) o próprio SQL (casas); (4) centróide da quadra."""
    res = {}
    by_num, by_lote = {}, {}
    if not lotes.empty:
        for r in lotes[lotes["lat"] != ""].itertuples(index=False):
            by_num.setdefault((r.quadra, r.num), []).append(r)
            if r.condominio == "00":
                by_lote[(r.quadra, r.lote)] = r
    for key, rows in grupo_setor:
        setor, quadra, logr_n, num = key
        hit = None
        how = "quadra"
        c = by_num.get((quadra, num)) if num else None
        if c:
            same = [r for r in c if r.logr_n == logr_n]
            pool = same or c
            cond = [r for r in pool if r.condominio != "00"]
            hit = (cond or pool)[0]
            how = "lote"
        if hit is None:
            for lote in rows["lote"]:
                if (quadra, lote) in by_lote:
                    hit = by_lote[(quadra, lote)]
                    how = "lote"
                    break
        if hit is not None:
            res[key] = (float(hit.lat), float(hit.lon), parse_poly(hit.poly), how)
        elif (setor, quadra) in quadra_cent:
            la, lo = quadra_cent[(setor, quadra)]
            res[key] = (la, lo, None, "quadra")
        else:
            res[key] = None
    return res


def id_estavel(key, usados):
    """ID do edifício que não muda entre atualizações (links compartilhados continuam valendo).

    setor (3 dígitos) + quadra (3) + hash do logradouro e número (5). Colisões na mesma quadra,
    raras, avançam para o próximo número livre."""
    setor, quadra, logr_n, num = key
    h = zlib.crc32(f"{logr_n}|{num}".encode("utf-8")) % 100000
    base = int(setor) * 10**8 + int(quadra) * 10**5
    while base + h in usados:
        h = (h + 1) % 100000
    usados.add(base + h)
    return base + h


def moda(s):
    s = [x for x in s if x]
    if not s:
        return ""
    return Counter(s).most_common(1)[0][0]


def nome_edificio(refs, bairros):
    """O campo 'Referência' costuma trazer o nome do condomínio (ED ..., COND ...)."""
    cands = [r for r in list(refs) + list(bairros) if r and re.search(r"\b(ED|EDIF|EDIFICIO|COND|CONDOMINIO|RES|RESIDENCIAL)\b", r)]
    if cands:
        return Counter(cands).most_common(1)[0][0]
    return ""


# ---------------------------------------------------------------- torres de um mesmo endereço
# letra só vale separada ("T E" é torre E; o "TE" de "BEM TE VI" não)
TORRE_RE = re.compile(r"\b(TORRE|TR|T|BLOCO|BL)(?:[\s.\-]*([0-9]{1,2})|[\s.\-]+([A-H]))\b")
CONDO_RE = re.compile(r"\b(?:COND|CONDOMINIO)\b\.?\s+(.+)")
CD_RE = re.compile(r"\bCD\s+(.+)")  # "CD" só vale no nome do prédio: no bairro costuma ser "Cidade"


def nomes_garagens(df):
    """{chave do edifício: Counter das referências das vagas de garagem que citam o condomínio}."""
    g = df[df["uso"].isin([23, 24]) & df["referencia"].str.contains(r"\b(?:CD|COND|CONDOMINIO)\b", regex=True)]
    out = {}
    for sql, logr, num, ref in zip(g["sql"], g["logradouro"], g["numero"], g["referencia"]):
        out.setdefault((sql[:3], sql[3:6], norm_logr(logr), fmt_num(num)), Counter())[ref] += 1
    return out


GENERICAS = set("E A O DE DA DO DAS DOS EM COM DEP DEPS DP DPS DEPOSITO VG VGS VAGA VAGAS SS SUBSOLO LAZER AND ANDAR "
                "RESIDENCIAL RES RESID EDIFICIO EDIF ED COND CONDOMINIO CD CLUBE CLUB FDS FUNDOS AP APTO APTOS APART "
                "DUPLEX COBERTURA COB LOJA SETOR ENT ENTRADA RUA BLOCO BLOCOS BL TORRE TORRES".split())


def limpa_nome(s):
    """Nome sem a torre e sem sobras: 'RESID AMERICA BL C' -> 'RESID AMERICA'; 'BL A E DEP' -> ''."""
    s = re.sub(r"[^A-Z0-9À-Ü ]", " ", TORRE_RE.sub(" ", s.upper()))
    s = re.sub(r"\s+", " ", s).strip()
    proprio = [w for w in s.split() if w not in GENERICAS and re.search(r"[A-ZÀ-Ü]{2}", w)]
    return s if any(len(w) >= 3 for w in proprio) else ""


def rotulo_torre(ref):
    m = TORRE_RE.search(ref.upper())
    if not m:
        return ""
    return ("T" if m[1].startswith("T") else "Bl ") + ((m[2] or m[3]).lstrip("0") or "0")


def sem_tipo(nome):
    return re.sub(r"^(?:EDIFICIO|EDIF|ED|E)\s+", "", nome)


def predios_distintos(g):
    """{SQL: nome do prédio} quando o endereço tem prédios com nomes diferentes e sem número de torre
    (ED MACIEIRA, ED PEREIRA, ED NOGUEIRA...). Cada nome precisa ter 5 ou mais unidades e 15% delas;
    nomes parecidos contam como um só, porque costumam ser grafias do mesmo prédio."""
    por_sql = {}
    for r in g:
        if r["planta"] or r["uso"] not in (20, 25) or not re.match(r"(?:EDIFICIO|EDIF|ED)\b", r["referencia"].upper()):
            continue
        nome = sem_tipo(limpa_nome(r["referencia"]))
        if nome:
            por_sql.setdefault(r["sql"][6:], Counter())[nome] += 1
    de = {k: c.most_common(1)[0][0] for k, c in por_sql.items()}
    cont = Counter(de.values())
    nomes = []
    for n, q in cont.most_common():
        if q < 5 or q < 0.15 * len(de):
            break
        if any(n in m or m in n or difflib.SequenceMatcher(None, n, m).ratio() >= 0.7 for m in nomes):
            return None
        nomes.append(n)
    if len(nomes) < 2 or sum(cont[n] for n in nomes) < 0.8 * len(de):
        return None
    return {k: n for k, n in de.items() if n in nomes}


def identifica_torres(g, refs_garagem, atual):
    """Para endereços com mais de uma torre: nome do condomínio e torre de cada unidade.

    Só age quando as guias citam pelo menos duas torres, cada uma em duas vendas ou mais; nos
    outros endereços devolve None e nada muda. `atual` é o nome que o endereço teria sem isso."""
    cont, por_sql, nomes_t, bases = Counter(), {}, {}, Counter()
    for r in g:
        if r["planta"]:
            continue
        t = rotulo_torre(r["referencia"]) or rotulo_torre(r["bairro"])
        if not t:
            continue
        cont[t] += 1
        por_sql.setdefault(r["sql"][6:], Counter())[t] += 1
        base = limpa_nome(r["referencia"]) if rotulo_torre(r["referencia"]) else ""
        nomes_t.setdefault(t, Counter())[base] += 1
        if base:
            bases[base] += 1
    torres = sorted(t for t, n in cont.items() if n >= 2)
    nomeados = None
    if len(torres) < 2 or sum(cont.values()) < 0.5 * len(g):
        nomeados = predios_distintos(g)
        if nomeados:
            torres = sorted(set(nomeados.values()))
            por_sql = {k: Counter([n]) for k, n in nomeados.items()}
            bases = Counter(f"ED {n}" for n in nomeados.values())
            nomes_t = {n: Counter([n]) for n in torres}
    if len(torres) < 2:
        return None
    torres.sort(key=lambda t: (t.rstrip("0123456789"), int(re.sub(r"\D", "", t) or 0)))

    # nome do condomínio, quando as guias citam ("CD MONTSERRAT", "COND GREEN VILLAGE")
    condo = Counter()
    for textos, regs in (([r["referencia"] for r in g], (CONDO_RE, CD_RE)), ([r["bairro"] for r in g], (CONDO_RE,))):
        for t in textos:
            for rx in regs:
                m = rx.search(t.upper())
                if m:
                    condo[limpa_nome(m[1])] += 1
    for ref, n in (refs_garagem or {}).items():
        m = CONDO_RE.search(ref.upper()) or CD_RE.search(ref.upper())
        if m:
            condo[limpa_nome(m[1])] += n
    condo.pop("", None)

    grupos = {}
    for b, n in bases.items():
        grupos.setdefault(sem_tipo(b), Counter())[b] += n
    total = sum(bases.values())
    por_nome = sorted(grupos.items(), key=lambda kv: -sum(kv[1].values()))
    relevantes = [k for k, c in por_nome if sum(c.values()) >= 0.1 * total]
    # sem pista melhor, fica o nome atual, só que sem a torre ("ED MATARAZZO BL B" -> "ED MATARAZZO")
    nome = limpa_nome(atual) if TORRE_RE.search(atual.upper()) else atual
    if condo and condo.most_common(1)[0][1] >= max(3, 0.05 * len(g)):
        achado = condo.most_common(1)[0][0]
        # se o nome atual já é o do condomínio, não mexe
        if achado not in atual.upper() or TORRE_RE.search(atual.upper()):
            nome = "CONDOMÍNIO " + achado
    elif not nomeados and total < max(4, 0.1 * len(g)):
        pass  # poucas guias trazem o nome da torre: não dá para confiar
    elif sum(por_nome[0][1].values()) >= 0.8 * total:
        nome = por_nome[0][1].most_common(1)[0][0]
    elif len(relevantes) == 2:
        nome = " E ".join(grupos[k].most_common(1)[0][0] for k in relevantes)
    elif len(relevantes) > 2:
        nome = ""  # torres com nomes diferentes e sem nome comum: o título vira o endereço

    lista = []
    for t in torres:
        base = sem_tipo(nomes_t[t].most_common(1)[0][0])
        comum = base and base in nome and len(relevantes) < 2
        lista.append(t if nomeados or not base or comum else f"{base} {t}")
    bairros = [re.sub(r"\s*\b(?:CD|COND|CONDOMINIO)\b.*$", "", r["bairro"]).strip() for r in g]
    return {
        "nome": nome,
        "bairro": moda([b for b in bairros if not re.search(r"\b(ED|COND|AP|BL|BLOCO|TORRE)\b", b)]),
        "nomes": lista,
        "por_sql": {k: c.most_common(1)[0][0] for k, c in por_sql.items() if c.most_common(1)[0][0] in torres},
        "busca": " ".join(sorted({f"{b} {t}" if b and b != t else t for t in torres for b in [nomes_t[t].most_common(1)[0][0]]})),
    }


# ---------------------------------------------------------------- vendas abaixo do mercado
def marca_baixas(g, nz):
    """Marca (r["baixa"]) e tira das estatísticas de preço as vendas com valor muito abaixo do mercado.

    O caso típico é a escritura passada anos depois pelo preço do contrato na planta. Duas condições:
    valor abaixo de 70% do venal de referência da época e, como essa referência às vezes está acima do
    mercado, também 40% ou mais abaixo do que pagaram em relação a ela as vendas mais caras (quartil de
    cima) do mesmo endereço em volta daquela data. Ficam de fora os endereços com menos de 5 vendas e
    aqueles em que a regra marcaria mais de 40% delas."""
    cs = [r for r in g if not math.isnan(r["m2"]) and nz(r["venal_ref"]) > 0]
    if len(cs) < 5:
        return
    razao = np.array([r["valor"] / r["venal_ref"] for r in cs])
    t = np.array([r["dnum"] // 10000 + (r["dnum"] // 100 % 100) / 12 for r in cs])
    baixas = []
    for i in np.flatnonzero(razao < 0.7):
        dist = np.abs(t - t[i])
        dist[i] = np.inf
        for janela in (3, 5):
            viz = razao[dist <= janela]
            if len(viz) >= 3:
                if razao[i] < 0.6 * np.percentile(viz, 75):
                    baixas.append(cs[i])
                break
    if len(baixas) <= 0.4 * len(cs):
        for r in baixas:
            r["baixa"] = True
            r["m2"] = math.nan


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    print("lendo ITBI...", flush=True)
    df, garagens = carrega_itbi()
    print("vendas residenciais", len(df), flush=True)
    quadras_gj, quadra_cent = carrega_quadras()

    df = df.sort_values("data", kind="stable")
    df["bkey"] = list(zip(df["setor"], df["quadra"], df["logr_n"], df["num"]))

    busca = []
    tiles = Camadas(TILES_SRC)
    total_ok = total_lote = 0
    usados = set()
    hoje = df["data"].max()
    corte_recente = hoje - pd.DateOffset(years=3)
    quadra_stats = {}

    ipca_f, ipca_ref = fatores_ipca()
    corte_antigo = (int((hoje - pd.DateOffset(years=8)).strftime("%Y%m%d")),
                    int((hoje - pd.DateOffset(years=5)).strftime("%Y%m%d")))
    camadas_q = {}

    cols = ["sql", "setor", "quadra", "lote", "num", "logradouro", "bairro", "referencia", "cep",
            "complemento", "data", "valor", "area_construida", "nat", "fin", "valor_financiado",
            "proporcao", "venal_ref", "uso", "padrao", "acc", "planta", "m2", "bkey"]
    df["dnum"] = df["data"].dt.strftime("%Y%m%d").astype(int)
    corte = int(corte_recente.strftime("%Y%m%d"))

    def indicadores(rows, minimo):
        """Valorização real em 5 anos, vendas por ano e % financiado, a partir das vendas."""
        out = {}
        real = lambda r: r["m2"] * ipca_f.get(r["dnum"] // 100, 1.0)  # noqa: E731
        rec = [real(r) for r in rows if r["dnum"] >= corte and not math.isnan(r["m2"])]
        ant = [real(r) for r in rows if corte_antigo[0] <= r["dnum"] < corte_antigo[1] and not math.isnan(r["m2"])]
        if len(rec) >= minimo and len(ant) >= minimo:
            out["val"] = round((float(np.median(rec)) / float(np.median(ant)) - 1) * 100)
        cv = [r for r in rows if r["nat"] == 1 and r["dnum"] >= corte]
        if cv:
            out["vol"] = round(len(cv) / 3, 1)
        if len(cv) >= minimo:
            out["fin"] = round(100 * sum(1 for r in cv if r["fin"] > 0) / len(cv))
        return out
    nz = lambda v, d=0: d if v is None or (isinstance(v, float) and math.isnan(v)) else v  # noqa: E731

    for setor, ds in df.groupby("setor", sort=True):
        lotes = carrega_lotes(setor)
        recs = ds[cols + ["dnum"]].to_dict("records")
        grupos = {}
        for r in recs:
            grupos.setdefault(r["bkey"], []).append(r)
        loc = localiza([(k, {"lote": [x for x, _ in sorted(Counter(r["lote"] for r in g).items(), key=lambda kv: (-kv[1], kv[0]))]}) for k, g in grupos.items()], lotes, quadra_cent)
        edificios = []
        qvals = {}
        qrows = {}
        qacc = {}
        for key, g in grupos.items():
            _, quadra, _, num = key
            marca_baixas(g, nz)
            qrows.setdefault(quadra, []).extend(g)
            for r in g:
                if r["dnum"] >= corte and not math.isnan(r["m2"]):
                    qvals.setdefault(quadra, []).append(r["m2"])
            L = loc.get(key)
            if L is None:
                continue
            lat, lon, poly, how = L
            bid = id_estavel(key, usados)
            total_ok += 1
            total_lote += how == "lote"
            vert = any(nz(r["uso"]) in (20, 21, 22, 25) or r["planta"] for r in g)
            unidades = len({r["sql"] for r in g})
            rec = [r["m2"] for r in g if r["dnum"] >= corte and not math.isnan(r["m2"])]
            med_rec = float(np.median(rec)) if rec else None
            accs = [int(r["acc"]) for r in g if nz(r["acc"]) > 1800]
            acc = Counter(accs).most_common(1)[0][0] if accs else None
            if acc:
                qacc.setdefault(quadra, []).append(acc)
            ind = indicadores(g, 3)
            nome = nome_edificio([r["referencia"] for r in g], [r["bairro"] for r in g])
            logr = moda([r["logradouro"] for r in g])
            bairro = moda([r["bairro"] for r in g if not re.search(r"\b(ED|COND|AP|BL)\b", r["bairro"])])
            torres = identifica_torres(g, garagens.get(key), nome)
            if torres:
                nome, bairro = torres["nome"], torres["bairro"]
            ceps = [str(int(r["cep"])) for r in g if nz(r["cep"]) > 0]
            vendas = [[
                r["dnum"], round(float(r["valor"]), 2), round(float(nz(r["area_construida"])), 1),
                r["complemento"], r["nat"], r["fin"], round(float(nz(r["valor_financiado"])), 2),
                round(float(nz(r["proporcao"], 100)), 2), round(float(nz(r["venal_ref"])), 2), r["sql"][6:],
                int(nz(r["uso"])), int(nz(r["padrao"])), int(r["acc"]) if nz(r["acc"]) > 1800 else 0,
                1 if r["planta"] else 0,
                # 14: valor bem abaixo do mercado (só aparece quando é o caso)
            ] + ([1] if r.get("baixa") else []) for r in g]
            endereco = f"{logr}, {num}" if num else f"{logr}, s/n"
            edificios.append({
                "id": bid, "q": quadra, "e": endereco, "nm": nome, "b": bairro,
                "cep": moda(ceps), "lat": round_coord(lat), "lon": round_coord(lon), "loc": how,
                "v": 1 if vert else 0, "u": unidades, "acc": acc,
                "m2": round(med_rec) if med_rec else None, "s": vendas,
                **({"tn": torres["nomes"], "tw": torres["por_sql"]} if torres else {}),
            })
            busca.append([bid, setor, round_coord(lat), round_coord(lon), endereco, nome, bairro, len(g),
                          1 if vert else 0, round(med_rec) if med_rec else None]
                         + ([torres["busca"]] if torres else []))
            m2p = round(med_rec) if med_rec else None
            tiles.write(feature({"type": "Point", "coordinates": [round_coord(lon), round_coord(lat)]},
                                {"id": bid, "s": setor, "n": len(g), "v": 1 if vert else 0,
                                 **({"m2": m2p} if m2p else {}), **({"acc": acc} if acc else {}), **ind}, "edificios"))
            if poly:
                tiles.write(feature({"type": "Polygon", "coordinates": [poly]}, {"id": bid}, "lotes"))
        for q, v in qvals.items():
            quadra_stats[(setor, q)] = (float(np.median(v)), len(v))
        for q, rows in qrows.items():
            ind = indicadores(rows, 5)
            if qacc.get(q):
                ind["acc"] = int(np.median(qacc[q]))
            camadas_q[(setor, q)] = ind
        size = gz_json(OUT / "setor" / f"{setor}.json.gz", {"setor": setor, "ed": edificios})
        print(f"setor {setor}: {len(edificios)} edificios, {len(ds)} vendas, {size/1e6:.1f} MB", flush=True)

    print(f"edifícios {total_ok}, no lote exato {total_lote} ({total_lote/total_ok:.1%})", flush=True)
    escreve_busca(busca)

    # quadras com o R$/m² mediano recente
    for f in quadras_gj["features"]:
        p = f["properties"]
        k = (p["cd_setor_fiscal"], p["cd_quadra_fiscal"])
        st = quadra_stats.get(k)
        props = {"s": k[0], "q": k[1]}
        if st:
            props.update({"m2": round(st[0]), "n": st[1]})
        props.update(camadas_q.get(k, {}))
        tiles.write(feature(f["geometry"], props, "quadras"))

    # ruas (só para os rótulos): avenidas e vias principais numa camada, demais ruas em outra
    with open(BASE / "segmento_logradouro.geojson", encoding="utf-8") as fh:
        ruas = json.load(fh)
    for f in ruas["features"]:
        p = f["properties"]
        nome = " ".join(x for x in [p.get("cd_tipo_logradouro"), p.get("cd_titulo_logradouro"),
                                    p.get("tx_preposicao_logradouro"), p.get("nm_logradouro")] if x)
        tipo = (p.get("cd_tipo_logradouro") or "").upper()
        rank = 1 if tipo in ("AV", "VD", "ROD", "EST", "MAR", "PTE", "TUN", "CMP") else 2
        tiles.write(feature(f["geometry"], {"n": titulo(nome)}, "avenidas" if rank == 1 else "ruas"))

    # distritos (contorno e rótulo) e metrô
    dist = json.load(open(BASE / "distrito_municipal.geojson", encoding="utf-8"))
    for f in dist["features"]:
        nome = titulo_nome(f["properties"]["nm_distrito_municipal"])
        tiles.write(feature(f["geometry"], {}, "distritos"))
        pt = shape(f["geometry"]).representative_point()
        tiles.write(feature({"type": "Point", "coordinates": [round(pt.x, 5), round(pt.y, 5)]},
                            {"n": nome}, "distritos_rotulo"))
    p = BASE / "linha_metro.geojson"
    if p.exists():
        for f in json.load(open(p, encoding="utf-8"))["features"]:
            cor = METRO_CORES.get((f["properties"].get("nm_linha_metro_trem") or "").upper())
            tiles.write(feature(f["geometry"], {"cor": cor} if cor else {}, "metro_linhas"))
    p = BASE / "estacao_metro.geojson"
    if p.exists():
        for f in json.load(open(p, encoding="utf-8"))["features"]:
            tiles.write(feature(f["geometry"], {"n": titulo_nome(f["properties"]["nm_estacao_metro_trem"])},
                                "metro_estacoes"))
    tiles.close()

    # faixas de cor do mapa (sétimos da distribuição do R$/m² por quadra)
    vals = sorted(v[0] for v in quadra_stats.values())
    breaks = []
    for i in range(1, 7):
        v = vals[len(vals) * i // 7]
        n = round(v / 250) * 250 if v < 5000 else round(v / 500) * 500
        if not breaks or n > breaks[-1]:
            breaks.append(n)
    while len(breaks) < 6:
        breaks.append(breaks[-1] + 1000)
    vols = sorted(v["vol"] for v in camadas_q.values() if "vol" in v)
    bvol = []
    for i in range(1, 7):
        v = vols[len(vols) * i // 7]
        n = round(v * 2) / 2 if v < 5 else round(v)
        if not bvol or n > bvol[-1]:
            bvol.append(n)
    while len(bvol) < 6:
        bvol.append(bvol[-1] * 2)
    camadas = {
        "m2": {"titulo": "R$/m² mediano, últimos 3 anos", "breaks": breaks, "fmt": "k", "tipo": "seq"},
        "val": {"titulo": "Variação real do R$/m² em 5 anos", "breaks": [-20, -10, -3, 3, 10, 20], "fmt": "pct", "tipo": "div"},
        "vol": {"titulo": "Vendas por ano, últimos 3 anos", "breaks": bvol, "fmt": "num", "tipo": "seq"},
        "fin": {"titulo": "Vendas com financiamento, últimos 3 anos", "breaks": [10, 20, 30, 40, 50, 60], "fmt": "pct0", "tipo": "seq"},
        "acc": {"titulo": "Ano de construção (mediana)", "breaks": [1965, 1980, 1990, 2000, 2010, 2018], "fmt": "ano", "tipo": "seq"},
    }

    top = sorted((r for r in busca if r[8] and re.search(r"TATUAP", f"{r[6]} {r[4]}")), key=lambda r: -r[7])[:8]
    meta = {
        "breaks": breaks,
        "camadas": camadas,
        "destaques": top,
        "atualizado": date.today().isoformat(),
        "ultima_venda": hoje.strftime("%Y-%m-%d"),
        "primeira_venda": df["data"].min().strftime("%Y-%m-%d"),
        "ipca_ref": ipca_ref,
        "ipca": {str(k): round(v, 5) for k, v in ipca_f.items()},
        "n_vendas": int(len(df)),
        "n_edificios": int(total_ok),
    }
    with open(OUT / "meta.json", "w", encoding="utf-8") as fh:
        json.dump(meta, fh, ensure_ascii=False)
    print("ok")


METRO_CORES = {"AZUL": "#0455a1", "VERDE": "#007e5e", "VERMELHA": "#ee372f", "AMARELA": "#ffd400",
               "LILÁS": "#9b3894", "LILAS": "#9b3894", "PRATA": "#9e9e9e", "OURO": "#c9a227", "LARANJA": "#f68b1f"}


def fatores_ipca():
    """{AAAAMM: fator que leva um valor daquele mês para reais do último mês do IPCA}."""
    ipca = json.load(open(VENDOR / "ipca.json", encoding="utf-8"))
    idx = []
    acc = 1.0
    for row in ipca:
        d, m, y = row["data"].split("/")
        acc *= 1 + float(row["valor"]) / 100
        idx.append((int(y) * 100 + int(m), acc))
    ultimo = idx[-1][1]
    return {k: ultimo / v for k, v in idx}, idx[-1][0]


def feature(geom, props, layer):
    """(camada, linha de GeoJSON) para o arquivo de entrada do tippecanoe daquela camada."""
    return layer, json.dumps({"type": "Feature", "geometry": geom, "properties": props},
                             ensure_ascii=False, separators=(",", ":")) + "\n"


class Camadas:
    """Um arquivo GeoJSON (uma feição por linha) por camada do mapa, em data/tiles_src/.

    Os zooms de cada camada ficam em pipeline/build_tiles.py."""

    def __init__(self, pasta):
        self.pasta = pasta
        self.arquivos = {}
        pasta.mkdir(parents=True, exist_ok=True)
        for f in pasta.glob("*.geojsonl"):
            f.unlink()

    def write(self, item):
        layer, line = item
        fh = self.arquivos.get(layer)
        if fh is None:
            fh = self.arquivos[layer] = open(self.pasta / f"{layer}.geojsonl", "w", encoding="utf-8", newline="\n")
        fh.write(line)

    def close(self):
        for fh in self.arquivos.values():
            fh.close()


def titulo_nome(s):
    minus = {"DE", "DA", "DO", "DAS", "DOS", "E"}
    return " ".join(w.lower() if w in minus else w.title() for w in (s or "").split())


def norm_busca(s):
    s = unicodedata.normalize("NFD", s or "")
    s = "".join(c for c in s if not unicodedata.combining(c)).upper()
    return re.sub(r"\s+", " ", re.sub(r"[^A-Z0-9 ]", " ", s)).strip()


def escreve_busca(busca, limite=6000):
    """Índice de busca dividido pelo começo das palavras.

    Cada edifício entra no arquivo de cada palavra (3+ letras) do endereço, do nome e do bairro,
    pela chave das 2 primeiras letras. Chaves com mais de `limite` edifícios são divididas em
    3 letras. O navegador baixa só o arquivo da palavra mais longa digitada."""
    pal = []
    por2 = {}
    for i, r in enumerate(busca):
        toks = {t for t in norm_busca(f"{r[4]} {r[5]} {r[6]} {r[10] if len(r) > 10 else ''}").split() if len(t) >= 3 and not t.isdigit()}
        pal.append(toks)
        for t in toks:
            por2.setdefault(t[:2], set()).add(i)
    split = sorted(k for k, v in por2.items() if len(v) > limite)
    shards = {}
    for i, toks in enumerate(pal):
        for t in toks:
            k = t[:3] if t[:2] in split else t[:2]
            shards.setdefault(k, set()).add(i)
    dest = OUT / "busca"
    if dest.exists():
        for f in dest.glob("*"):
            f.unlink()
    total = 0
    for k, ids in shards.items():
        total += gz_json(dest / f"{k}.json.gz", [busca[i] for i in sorted(ids)])
    with open(dest / "index.json", "w", encoding="utf-8") as fh:
        json.dump({"split": split}, fh)
    print(f"busca: {len(shards)} arquivos, {total / 1e6:.0f} MB sem compressão", flush=True)


def quantize(g):
    def q(c):
        if isinstance(c[0], (int, float)):
            return [round(c[0], 5), round(c[1], 5)]
        return [q(x) for x in c]
    return {"type": g["type"], "coordinates": q(g["coordinates"])}


ABREV = {"R": "R.", "AV": "Av.", "PC": "Pç.", "AL": "Al.", "TV": "Tv.", "EST": "Estr.",
         "PCA": "Pç.", "VD": "Vd.", "LG": "Lgo.", "PTE": "Pte.", "ROD": "Rod.", "VL": "Vila"}


def titulo(nome):
    parts = nome.split()
    if not parts:
        return ""
    head = ABREV.get(parts[0], parts[0].title())
    minus = {"DE", "DA", "DO", "DAS", "DOS", "E"}
    rest = [w.lower() if w in minus else w.title() for w in parts[1:]]
    return " ".join([head] + rest)


if __name__ == "__main__":
    main()
