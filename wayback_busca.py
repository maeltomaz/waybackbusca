#!/usr/bin/env python3
"""
wayback_busca.py - Procura comentários seus em páginas arquivadas no web.archive.org.

O Wayback Machine NÃO tem busca de texto completo. Esta ferramenta:
  1. lista as capturas de um site/caminho pela API CDX (busca por URL);
  2. baixa cada página arquivada (versão original, sem a barra do Wayback);
  3. procura no texto as palavras-chave / nome de usuário e mostra o trecho.

Exemplos:
  python wayback_busca.py -u "forum.exemplo.com/threads/" -p "meuapelido" "minha frase"
  python wayback_busca.py -u "exemplo.com.br/noticias/" -p "Fulano Silva" --de 2008 --ate 2012
  python wayback_busca.py -u "site.com/members/meuapelido" --filtro-url "comment|post" -p meuapelido

Requisitos: pip install requests beautifulsoup4
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import html
import json
import os
import re
import sys
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

import requests
from bs4 import BeautifulSoup

CDX_URL = "https://web.archive.org/cdx/search/cdx"
RAW_URL = "https://web.archive.org/web/{ts}id_/{url}"     # conteúdo original
VIEW_URL = "https://web.archive.org/web/{ts}/{url}"       # link para abrir no navegador
UA = "wayback-busca/1.0 (ferramenta pessoal de busca)"

# extensões que nunca contêm comentários
SKIP_EXT = re.compile(r"\.(jpg|jpeg|png|gif|webp|svg|ico|css|js|woff2?|ttf|eot|mp3|mp4|avi|zip|rar|pdf|swf|xml|rss)(\?|$)", re.I)


# ---------------------------------------------------------------- utilidades
def normalizar(txt: str) -> str:
    """minúsculas e sem acentos, para comparar 'comentário' == 'comentario'."""
    txt = unicodedata.normalize("NFKD", txt)
    return "".join(c for c in txt if not unicodedata.combining(c)).lower()


def sessao() -> requests.Session:
    s = requests.Session()
    s.headers["User-Agent"] = UA
    return s


def get_com_retry(s: requests.Session, url: str, params=None, tentativas=5, timeout=60):
    espera = 5
    for i in range(tentativas):
        try:
            r = s.get(url, params=params, timeout=timeout)
            if r.status_code == 429 or r.status_code >= 500:
                raise requests.HTTPError(f"HTTP {r.status_code}")
            return r
        except requests.RequestException as e:
            if i == tentativas - 1:
                raise
            print(f"  ! {e} - nova tentativa em {espera}s", file=sys.stderr)
            time.sleep(espera)
            espera *= 2


# ---------------------------------------------------------------- passo 1: CDX
def listar_capturas(s, alvo: str, de: str | None, ate: str | None,
                    filtro_url: str | None, limite: int, uma_por_url: bool,
                    ao_progredir=None, parar=None):
    """Retorna lista de (timestamp, url_original) via API CDX, com paginação."""
    alvo = re.sub(r"^https?://", "", alvo.strip())
    match_type = "prefix"
    if alvo.endswith("*"):
        alvo = alvo.rstrip("*")
    if alvo.startswith("*."):
        match_type, alvo = "domain", alvo[2:]

    params = {
        "url": alvo,
        "matchType": match_type,
        "output": "json",
        "fl": "timestamp,original,mimetype,statuscode,digest",
        "filter": ["statuscode:200", "mimetype:text/html"],
        "collapse": "urlkey" if uma_por_url else "digest",
        "limit": 5000,
        "showResumeKey": "true",
    }
    if de:
        params["from"] = de
    if ate:
        params["to"] = ate

    regex = re.compile(filtro_url, re.I) if filtro_url else None
    capturas, vistos = [], set()
    while True:
        r = get_com_retry(s, CDX_URL, params=params, timeout=120)
        if r.status_code != 200:
            print(f"Erro na API CDX: HTTP {r.status_code}: {r.text[:300]}", file=sys.stderr)
            break
        linhas = r.json() if r.text.strip() else []
        if not linhas:
            break
        resume = None
        # última linha pode ser a resumeKey, precedida de uma linha vazia
        if len(linhas) >= 2 and linhas[-2] == [] and len(linhas[-1]) == 1:
            resume = linhas[-1][0]
            linhas = linhas[:-2]
        for row in linhas[1:]:  # linha 0 é o cabeçalho
            ts, orig, _mime, _st, digest = row
            if SKIP_EXT.search(orig):
                continue
            if regex and not regex.search(orig):
                continue
            if digest in vistos:
                continue
            vistos.add(digest)
            capturas.append((ts, orig))
            if limite and len(capturas) >= limite:
                return capturas
        print(f"  ... {len(capturas)} capturas listadas", file=sys.stderr)
        if ao_progredir:
            ao_progredir(len(capturas))
        if not resume or (parar and parar.is_set()):
            break
        params["resumeKey"] = resume
        time.sleep(1)
    return capturas


# ---------------------------------------------------------------- passo 2/3: baixar e buscar
def extrair_texto(html_bruto: str) -> str:
    sopa = BeautifulSoup(html_bruto, "html.parser")
    for tag in sopa(["script", "style", "noscript", "head"]):
        tag.decompose()
    texto = sopa.get_text(" ", strip=True)
    return re.sub(r"\s+", " ", texto)


def buscar_trechos(texto: str, termos: list[str], todos: bool, contexto: int = 160):
    """Retorna lista de (termo, trecho). Comparação sem acento/maiúscula."""
    # Para recortar o texto original corretamente, normalizamos caractere a caractere.
    mapa, buf = [], []
    for i, c in enumerate(texto):
        n = normalizar(c)
        buf.append(n)
        mapa.extend([i] * len(n))
    norm = "".join(buf)

    achados, termos_achados = [], set()
    for termo in termos:
        t = normalizar(termo)
        for m in re.finditer(re.escape(t), norm):
            ini, fim = mapa[m.start()], mapa[m.end() - 1] + 1
            a, b = max(0, ini - contexto), min(len(texto), fim + contexto)
            trecho = ("…" if a else "") + texto[a:b] + ("…" if b < len(texto) else "")
            achados.append((termo, trecho))
            termos_achados.add(termo)
            if sum(1 for x in achados if x[0] == termo) >= 3:  # no máx. 3 trechos por termo
                break
    if todos and len(termos_achados) < len(termos):
        return []
    return achados


class Cache:
    """Guarda o texto já baixado para poder interromper e retomar sem rebaixar."""
    def __init__(self, pasta):
        self.pasta = pasta
        os.makedirs(pasta, exist_ok=True)

    def _arq(self, ts, url):
        return os.path.join(self.pasta, hashlib.sha1(f"{ts}|{url}".encode()).hexdigest() + ".txt")

    def ler(self, ts, url):
        p = self._arq(ts, url)
        if os.path.exists(p):
            with open(p, encoding="utf-8") as f:
                return f.read()
        return None

    def gravar(self, ts, url, texto):
        with open(self._arq(ts, url), "w", encoding="utf-8") as f:
            f.write(texto)


def processar(s, cache, ts, url, termos, todos, pausa):
    texto = cache.ler(ts, url)
    if texto is None:
        time.sleep(pausa)
        r = get_com_retry(s, RAW_URL.format(ts=ts, url=url))
        if r.status_code != 200:
            return None
        r.encoding = r.apparent_encoding if not r.encoding or r.encoding.lower() == "iso-8859-1" else r.encoding
        texto = extrair_texto(r.text)
        cache.gravar(ts, url, texto)
    achados = buscar_trechos(texto, termos, todos)
    if not achados:
        return None
    return {"timestamp": ts, "url": url, "link": VIEW_URL.format(ts=ts, url=url), "achados": achados}


# ---------------------------------------------------------------- relatórios
def data_fmt(ts):
    try:
        return datetime.strptime(ts[:14], "%Y%m%d%H%M%S").strftime("%d/%m/%Y")
    except ValueError:
        return ts


def salvar_csv(resultados, caminho):
    with open(caminho, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["data", "termo", "trecho", "link_wayback", "url_original"])
        for r in resultados:
            for termo, trecho in r["achados"]:
                w.writerow([data_fmt(r["timestamp"]), termo, trecho, r["link"], r["url"]])


def salvar_html(resultados, caminho, termos):
    def marcar(trecho):
        t = html.escape(trecho)
        for termo in termos:
            t = re.sub(f"({re.escape(html.escape(termo))})", r"<mark>\1</mark>", t, flags=re.I)
        return t

    itens = []
    for r in resultados:
        trechos = "".join(f"<blockquote><b>{html.escape(t)}</b>: {marcar(x)}</blockquote>" for t, x in r["achados"])
        itens.append(f"""<article><h3>{data_fmt(r['timestamp'])} -
<a href="{html.escape(r['link'])}" target="_blank">{html.escape(r['url'])}</a></h3>{trechos}</article>""")
    with open(caminho, "w", encoding="utf-8") as f:
        f.write(f"""<!DOCTYPE html><html lang="pt-BR"><meta charset="utf-8">
<title>Resultados Wayback</title>
<style>body{{font:15px/1.5 system-ui,sans-serif;max-width:900px;margin:2rem auto;padding:0 1rem;color:#222}}
article{{border-bottom:1px solid #ddd;padding:.5rem 0}}h3{{font-size:1rem;margin:.5rem 0}}
blockquote{{margin:.3rem 0 .3rem 1rem;color:#444}}mark{{background:#ffe58a}}</style>
<h1>{len(resultados)} páginas encontradas</h1><p>Termos: {html.escape(', '.join(termos))}</p>
{''.join(itens)}</html>""")


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser(description="Busca seus comentários em páginas do web.archive.org")
    ap.add_argument("-u", "--url", action="append", required=True,
                    help="site ou prefixo de URL (pode repetir). Ex.: forum.com/threads/  ou  *.blogspot.com")
    ap.add_argument("-p", "--palavras", nargs="+", required=True,
                    help="palavras-chave, apelido, nome, frases (use aspas para frases)")
    ap.add_argument("--todos", action="store_true", help="exigir TODAS as palavras na mesma página")
    ap.add_argument("--de", help="ano/data inicial (ex.: 2009 ou 20090601)")
    ap.add_argument("--ate", help="ano/data final")
    ap.add_argument("--filtro-url", help="regex que a URL precisa conter (ex.: 'topic|thread|comment')")
    ap.add_argument("--limite", type=int, default=2000, help="máx. de páginas por URL alvo (0 = sem limite)")
    ap.add_argument("--todas-versoes", action="store_true",
                    help="verificar todas as versões de cada URL (padrão: só a mais recente de cada URL, mais rápido)")
    ap.add_argument("--threads", type=int, default=3, help="downloads simultâneos (não exagere)")
    ap.add_argument("--pausa", type=float, default=1.0, help="segundos entre downloads por thread")
    ap.add_argument("--saida", default="resultados", help="nome base dos arquivos de saída")
    ap.add_argument("--cache", default=".cache_wayback", help="pasta de cache")
    args = ap.parse_args()

    s, cache = sessao(), Cache(args.cache)
    capturas = []
    for alvo in args.url:
        print(f"[1/2] Listando capturas de {alvo} ...", file=sys.stderr)
        capturas += listar_capturas(s, alvo, args.de, args.ate, args.filtro_url,
                                    args.limite, uma_por_url=not args.todas_versoes)
    print(f"      {len(capturas)} páginas para verificar", file=sys.stderr)
    if not capturas:
        print("Nenhuma captura encontrada. Confira a URL (sem http://) ou o período.", file=sys.stderr)
        return

    print("[2/2] Baixando e procurando ... (Ctrl+C interrompe; o cache permite retomar)", file=sys.stderr)
    resultados, feitos = [], 0
    try:
        with ThreadPoolExecutor(max_workers=args.threads) as ex:
            futs = {ex.submit(processar, s, cache, ts, url, args.palavras, args.todos, args.pausa): (ts, url)
                    for ts, url in capturas}
            for fut in as_completed(futs):
                feitos += 1
                try:
                    r = fut.result()
                except Exception as e:
                    print(f"  ! falhou {futs[fut][1]}: {e}", file=sys.stderr)
                    continue
                if r:
                    resultados.append(r)
                    print(f"  ✔ [{data_fmt(r['timestamp'])}] {r['url']}")
                if feitos % 25 == 0:
                    print(f"  ... {feitos}/{len(capturas)} verificadas, {len(resultados)} com resultado",
                          file=sys.stderr)
    except KeyboardInterrupt:
        print("\nInterrompido - salvando o que já foi encontrado.", file=sys.stderr)

    resultados.sort(key=lambda r: r["timestamp"])
    salvar_csv(resultados, args.saida + ".csv")
    salvar_html(resultados, args.saida + ".html", args.palavras)
    with open(args.saida + ".json", "w", encoding="utf-8") as f:
        json.dump(resultados, f, ensure_ascii=False, indent=1)
    print(f"\n{len(resultados)} páginas com resultado -> {args.saida}.html / .csv / .json")


if __name__ == "__main__":
    main()
