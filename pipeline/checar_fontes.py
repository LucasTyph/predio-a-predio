"""Verifica se a Fazenda publicou planilha de ITBI nova desde a última versão do site.

Compara os links .xlsx da página da Fazenda com data/fontes.json do site publicado (gravado por
download_itbi.py na última atualização). Roda todo dia no GitHub Actions (checar.yml), que só
dispara a atualização completa quando a lista muda.

Uso: python -I pipeline/checar_fontes.py URL_DO_SITE
Escreve mudou=true|false em $GITHUB_OUTPUT, se existir. Se a página da Fazenda não responder,
responde mudou=false (tenta de novo no dia seguinte) e sai com código 0.
"""
import json
import os
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from download_itbi import UA, links  # noqa: E402


def publicadas(site):
    url = site.rstrip("/") + f"/data/fontes.json?t={int(time.time())}"
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=60) as r:
            return set(json.load(r)["itbi"])
    except Exception as e:  # noqa: BLE001
        print(f"Sem lista de planilhas no site ({e}); vale como mudança.")
        return None


def main():
    if len(sys.argv) < 2:
        raise SystemExit(__doc__)
    try:
        pagina = set(links())
    except Exception as e:  # noqa: BLE001
        print(f"::warning::A página da Fazenda não respondeu ({e}). Tenta de novo amanhã.")
        pagina = None
    if not pagina:
        mudou = False
    else:
        site = publicadas(sys.argv[1])
        mudou = site is None or pagina != site
        if site is not None:
            for u in sorted(pagina - site):
                print("nova:", u)
            for u in sorted(site - pagina):
                print("saiu:", u)
    print("mudou =", mudou)
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write(f"mudou={'true' if mudou else 'false'}\n")


if __name__ == "__main__":
    main()
