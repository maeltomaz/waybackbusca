#!/usr/bin/env python3
"""
Wayback Busca - interface gráfica (no navegador) para procurar seus comentários
em páginas arquivadas no web.archive.org.

Ao abrir, inicia um pequeno servidor local (só acessível neste computador) e abre
o navegador. Fechar a janela preta encerra o programa.
"""
from __future__ import annotations

import csv
import io
import json
import os
import socket
import sys
import tempfile
import threading
import time
import uuid
import webbrowser
from concurrent.futures import ThreadPoolExecutor, as_completed
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import wayback_busca as wb

PASTA_DADOS = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "WaybackBusca")
CACHE = wb.Cache(os.path.join(PASTA_DADOS, "cache"))
TRABALHOS: dict[str, "Trabalho"] = {}


class Trabalho:
    def __init__(self, cfg: dict):
        self.id = uuid.uuid4().hex[:10]
        self.cfg = cfg
        self.fase = "listando"          # listando | buscando | concluido | parado | erro
        self.listadas = 0
        self.total = 0
        self.feitos = 0
        self.falhas = 0
        self.resultados: list[dict] = []
        self.mensagem = ""
        self.parar = threading.Event()
        self.lock = threading.Lock()

    def estado(self, desde: int = 0):
        with self.lock:
            return {
                "fase": self.fase, "listadas": self.listadas, "total": self.total,
                "feitos": self.feitos, "falhas": self.falhas, "mensagem": self.mensagem,
                "qtd": len(self.resultados), "novos": self.resultados[desde:],
            }

    def rodar(self):
        try:
            self._rodar()
        except Exception as e:  # noqa: BLE001
            with self.lock:
                self.fase, self.mensagem = "erro", f"{type(e).__name__}: {e}"

    def _rodar(self):
        c = self.cfg
        s = wb.sessao()
        capturas = []
        for alvo in c["sites"]:
            if self.parar.is_set():
                break
            base = len(capturas)

            def prog(n, base=base):
                self.listadas = base + n
            capturas += wb.listar_capturas(s, alvo, c["de"] or None, c["ate"] or None,
                                           c["filtro_url"] or None, c["limite"],
                                           uma_por_url=not c["todas_versoes"],
                                           ao_progredir=prog, parar=self.parar)
            self.listadas = len(capturas)

        with self.lock:
            self.total = len(capturas)
            self.fase = "buscando"
        if not capturas:
            self.fase = "concluido"
            self.mensagem = "Nenhuma página arquivada encontrada para esses endereços/período."
            return

        def tarefa(ts, url):
            if self.parar.is_set():
                return None
            return wb.processar(s, CACHE, ts, url, c["palavras"], c["todos"], 0.8)

        with ThreadPoolExecutor(max_workers=3) as ex:
            futs = [ex.submit(tarefa, ts, url) for ts, url in capturas]
            for fut in as_completed(futs):
                try:
                    r = fut.result()
                except Exception:  # noqa: BLE001
                    r = None
                    self.falhas += 1
                with self.lock:
                    self.feitos += 1
                    if r:
                        r["data"] = wb.data_fmt(r["timestamp"])
                        self.resultados.append(r)
                if self.parar.is_set():
                    for f in futs:
                        f.cancel()
        with self.lock:
            self.resultados.sort(key=lambda r: r["timestamp"])
            self.fase = "parado" if self.parar.is_set() else "concluido"


def linhas(txt: str) -> list[str]:
    return [x.strip() for x in (txt or "").splitlines() if x.strip()]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _enviar(self, codigo, corpo: bytes, tipo="application/json; charset=utf-8", extra=None):
        self.send_response(codigo)
        self.send_header("Content-Type", tipo)
        self.send_header("Content-Length", str(len(corpo)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(corpo)

    def _json(self, obj, codigo=200):
        self._enviar(codigo, json.dumps(obj, ensure_ascii=False).encode())

    def do_GET(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path == "/":
            return self._enviar(200, PAGINA.encode(), "text/html; charset=utf-8")
        if u.path == "/api/estado":
            t = TRABALHOS.get(q.get("id", ""))
            if not t:
                return self._json({"erro": "busca não encontrada"}, 404)
            return self._json(t.estado(int(q.get("desde", 0))))
        if u.path == "/api/exportar":
            t = TRABALHOS.get(q.get("id", ""))
            if not t:
                return self._json({"erro": "busca não encontrada"}, 404)
            fmt = q.get("formato", "csv")
            with tempfile.TemporaryDirectory() as d:
                arq = os.path.join(d, "r." + fmt)
                if fmt == "html":
                    wb.salvar_html(t.resultados, arq, t.cfg["palavras"])
                else:
                    fmt = "csv"
                    wb.salvar_csv(t.resultados, arq)
                with open(arq, "rb") as f:
                    corpo = f.read()
            tipo = "text/csv; charset=utf-8" if fmt == "csv" else "text/html; charset=utf-8"
            return self._enviar(200, corpo, tipo, {
                "Content-Disposition": f'attachment; filename="wayback_resultados.{fmt}"'})
        self._json({"erro": "não encontrado"}, 404)

    def do_POST(self):
        u = urlparse(self.path)
        n = int(self.headers.get("Content-Length", 0))
        dados = json.loads(self.rfile.read(n) or b"{}")
        if u.path == "/api/buscar":
            cfg = {
                "sites": linhas(dados.get("sites")),
                "palavras": linhas(dados.get("palavras")),
                "todos": bool(dados.get("todos")),
                "de": (dados.get("de") or "").strip(),
                "ate": (dados.get("ate") or "").strip(),
                "filtro_url": (dados.get("filtro_url") or "").strip(),
                "limite": int(dados.get("limite") or 0),
                "todas_versoes": bool(dados.get("todas_versoes")),
            }
            if not cfg["sites"] or not cfg["palavras"]:
                return self._json({"erro": "Informe pelo menos um site e uma palavra-chave."}, 400)
            t = Trabalho(cfg)
            TRABALHOS[t.id] = t
            threading.Thread(target=t.rodar, daemon=True).start()
            return self._json({"id": t.id})
        if u.path == "/api/parar":
            t = TRABALHOS.get(dados.get("id", ""))
            if t:
                t.parar.set()
            return self._json({"ok": True})
        self._json({"erro": "não encontrado"}, 404)


PAGINA = r"""<!DOCTYPE html>
<html lang="pt-BR"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Wayback Busca</title>
<style>
:root{--bg:#f6f7f9;--card:#fff;--tx:#1d2330;--mut:#667085;--bd:#e3e6ec;--ac:#2f5bd3;--ac2:#e8eefc;--mk:#ffe58a}
@media (prefers-color-scheme:dark){:root{--bg:#14171c;--card:#1d2128;--tx:#e6e8ec;--mut:#9aa3b2;--bd:#2c323c;--ac:#7c9cf5;--ac2:#232c40;--mk:#6b5a12}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--tx);font:15px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1000px;margin:0 auto;padding:28px 20px 60px}
h1{font-size:22px;margin:0 0 4px}p.sub{color:var(--mut);margin:0 0 20px}
.card{background:var(--card);border:1px solid var(--bd);border-radius:12px;padding:18px 20px;margin-bottom:16px}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:16px}@media(max-width:720px){.grid{grid-template-columns:1fr}}
label{display:block;font-weight:600;font-size:13px;margin-bottom:4px}
.dica{font-weight:400;color:var(--mut);font-size:12.5px;margin:2px 0 6px}
textarea,input[type=text],input[type=number]{width:100%;padding:8px 10px;border:1px solid var(--bd);border-radius:8px;background:var(--bg);color:var(--tx);font:inherit}
textarea{min-height:92px;resize:vertical}
.linha{display:flex;gap:12px;flex-wrap:wrap;align-items:flex-end}.linha>div{flex:1;min-width:120px}
.chk{display:flex;gap:8px;align-items:center;font-weight:400;font-size:14px;margin:6px 0}
details summary{cursor:pointer;color:var(--mut);font-size:14px;margin:6px 0}
button{font:inherit;font-weight:600;border:0;border-radius:8px;padding:10px 18px;cursor:pointer}
.pri{background:var(--ac);color:#fff}.sec{background:var(--ac2);color:var(--ac)}button:disabled{opacity:.5;cursor:default}
.barra{height:8px;background:var(--ac2);border-radius:99px;overflow:hidden;margin:10px 0 6px}.barra i{display:block;height:100%;width:0;background:var(--ac);transition:width .3s}
#status{color:var(--mut);font-size:14px}
.res{border-top:1px solid var(--bd);padding:12px 0}.res:first-child{border-top:0}
.res h3{font-size:14.5px;margin:0 0 4px;word-break:break-all}.res h3 span{color:var(--mut);font-weight:400;margin-right:6px}
.res a{color:var(--ac);text-decoration:none}.res a:hover{text-decoration:underline}
.tr{margin:4px 0 0 12px;padding-left:10px;border-left:3px solid var(--bd);font-size:14px}
.tr b{font-size:12px;color:var(--mut);font-weight:600;margin-right:4px}mark{background:var(--mk);color:inherit;border-radius:2px}
.vazio{color:var(--mut);text-align:center;padding:20px}.erro{color:#d33}
.topo{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap}
</style></head><body><main>
<h1>Wayback Busca</h1>
<p class="sub">Procure comentários seus em páginas antigas guardadas no web.archive.org.</p>

<div class="card">
 <div class="grid">
  <div>
   <label for="sites">Onde procurar</label>
   <p class="dica">Um site ou endereço por linha, sem http://. Ex.: <code>forum.exemplo.com/threads/</code>. Para incluir subdomínios use <code>*.exemplo.com</code>.</p>
   <textarea id="sites" placeholder="forum.exemplo.com/topic/"></textarea>
  </div>
  <div>
   <label for="palavras">O que procurar</label>
   <p class="dica">Seu apelido, nome ou frases que você lembra. Um por linha. Acentos e maiúsculas não importam.</p>
   <textarea id="palavras" placeholder="meuapelido&#10;Fulano da Silva"></textarea>
   <label class="chk"><input type="checkbox" id="todos"> Exigir todos os termos na mesma página</label>
  </div>
 </div>
 <details><summary>Opções avançadas</summary>
  <div class="linha">
   <div><label for="de">Ano inicial</label><input type="text" id="de" placeholder="ex.: 2008"></div>
   <div><label for="ate">Ano final</label><input type="text" id="ate" placeholder="ex.: 2014"></div>
   <div style="flex:2"><label for="filtro">A URL precisa conter</label><input type="text" id="filtro" placeholder="ex.: topic|comment|thread"></div>
   <div><label for="limite">Máx. páginas por site</label><input type="number" id="limite" value="2000" min="0"></div>
  </div>
  <label class="chk"><input type="checkbox" id="versoes"> Verificar todas as versões de cada página (mais lento)</label>
 </details>
 <div style="margin-top:12px;display:flex;gap:10px">
  <button class="pri" id="btBuscar">Buscar</button>
  <button class="sec" id="btParar" disabled>Parar</button>
 </div>
 <div id="prog" hidden><div class="barra"><i id="barra"></i></div><div id="status"></div></div>
</div>

<div class="card">
 <div class="topo"><strong id="titRes">Resultados</strong>
  <div><button class="sec" id="btCsv" disabled>Baixar planilha (CSV)</button>
  <button class="sec" id="btHtml" disabled>Baixar relatório (HTML)</button></div></div>
 <div id="lista"><div class="vazio">Os resultados aparecem aqui enquanto a busca roda.</div></div>
</div>
</main>
<script>
const $=id=>document.getElementById(id);
let atual=null,desde=0,timer=null,termos=[];
const esc=s=>s.replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const semAc=s=>s.normalize('NFD').replace(/[̀-ͯ]/g,'').toLowerCase();
function marcar(txt){
  // destaca termos ignorando acento/maiúscula (comparando caractere a caractere)
  const n=[],map=[];for(let i=0;i<txt.length;i++){const c=semAc(txt[i]);for(const _ of c){map.push(i)}n.push(c)}
  const norm=n.join(''),faixas=[];
  for(const t of termos){const tt=semAc(t);if(!tt)continue;let p=0;while((p=norm.indexOf(tt,p))>=0){faixas.push([map[p],map[p+tt.length-1]+1]);p+=tt.length}}
  faixas.sort((a,b)=>a[0]-b[0]);let out='',pos=0;
  for(const [a,b] of faixas){if(a<pos)continue;out+=esc(txt.slice(pos,a))+'<mark>'+esc(txt.slice(a,b))+'</mark>';pos=b}
  return out+esc(txt.slice(pos));
}
function addRes(r){
  const l=$('lista');if(l.querySelector('.vazio'))l.innerHTML='';
  const d=document.createElement('div');d.className='res';
  d.innerHTML=`<h3><span>${esc(r.data)}</span><a href="${esc(r.link)}" target="_blank" rel="noopener">${esc(r.url)}</a></h3>`+
    (()=>{const g=new Map();for(const [t,x] of r.achados){g.has(x)?g.get(x).push(t):g.set(x,[t])}
      return [...g].map(([x,ts])=>`<div class="tr"><b>${esc(ts.join(', '))}</b>${marcar(x)}</div>`).join('')})();
  l.appendChild(d);
}
async function buscar(){
  const corpo={sites:$('sites').value,palavras:$('palavras').value,todos:$('todos').checked,de:$('de').value,ate:$('ate').value,
    filtro_url:$('filtro').value,limite:$('limite').value,todas_versoes:$('versoes').checked};
  termos=corpo.palavras.split('\n').map(s=>s.trim()).filter(Boolean);
  const r=await fetch('/api/buscar',{method:'POST',body:JSON.stringify(corpo)});const j=await r.json();
  if(!r.ok){alert(j.erro);return}
  atual=j.id;desde=0;$('lista').innerHTML='<div class="vazio">Procurando…</div>';$('titRes').textContent='Resultados';
  $('btBuscar').disabled=true;$('btParar').disabled=false;$('btCsv').disabled=$('btHtml').disabled=true;$('prog').hidden=false;
  timer=setInterval(atualizar,1000);atualizar();
}
async function atualizar(){
  let j;try{j=await (await fetch('/api/estado?id='+atual+'&desde='+desde)).json()}catch(e){$('status').innerHTML='<span class="erro">O programa foi fechado.</span>';clearInterval(timer);return}
  j.novos.forEach(addRes);desde+=j.novos.length;
  $('titRes').textContent=`Resultados (${j.qtd})`;if(j.qtd){$('btCsv').disabled=$('btHtml').disabled=false}
  let txt='',pct=0;
  if(j.fase==='listando'){txt=`Listando páginas arquivadas… ${j.listadas} encontradas`;pct=3}
  else{pct=j.total?100*j.feitos/j.total:100;txt=`Verificando páginas: ${j.feitos} de ${j.total}`+(j.falhas?` (${j.falhas} falharam)`:'')}
  if(['concluido','parado','erro'].includes(j.fase)){
    clearInterval(timer);$('btBuscar').disabled=false;$('btParar').disabled=true;
    txt={concluido:'Concluído. ',parado:'Busca interrompida. ',erro:''}[j.fase]+txt;
    if(j.fase==='erro')txt=`<span class="erro">Erro: ${esc(j.mensagem)}</span>`;
    else if(j.mensagem)txt+=' — '+esc(j.mensagem);
    if(j.fase!=='erro'&&!j.qtd)$('lista').innerHTML='<div class="vazio">Nenhum resultado. Tente outros termos, outro endereço ou outro período.</div>';
    if(j.fase==='concluido')pct=100;
  }
  $('barra').style.width=pct+'%';$('status').innerHTML=txt;
}
$('btBuscar').onclick=buscar;
$('btParar').onclick=()=>fetch('/api/parar',{method:'POST',body:JSON.stringify({id:atual})});
$('btCsv').onclick=()=>location.href='/api/exportar?formato=csv&id='+atual;
$('btHtml').onclick=()=>location.href='/api/exportar?formato=html&id='+atual;
</script></body></html>"""


def porta_livre(preferida=8765):
    for p in (preferida, 0):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", p))
                return s.getsockname()[1]
            except OSError:
                continue
    return 0


def main():
    porta = porta_livre()
    srv = ThreadingHTTPServer(("127.0.0.1", porta), Handler)
    url = f"http://127.0.0.1:{srv.server_address[1]}/"
    print("=" * 56)
    print("  Wayback Busca está rodando.")
    print(f"  Se o navegador não abrir sozinho, acesse: {url}")
    print("  Para encerrar, feche esta janela.")
    print("=" * 56)
    if "--sem-navegador" not in sys.argv:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
