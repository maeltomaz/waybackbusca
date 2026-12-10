# wayback_busca

Procura comentários seus em páginas arquivadas no web.archive.org.

## Versão com interface (Windows)

1. Na página **Releases** deste repositório, baixe `WaybackBusca.exe`.
2. Dê dois cliques. Uma janela preta abre e, em seguida, o navegador mostra a tela de busca.
3. Preencha **Onde procurar** e **O que procurar** e clique em **Buscar**.
4. Para encerrar, feche a janela preta.

Na primeira vez, o Windows pode mostrar "O Windows protegeu o computador". Isso acontece com todo
programa sem assinatura digital paga. Clique em **Mais informações** e depois em **Executar assim mesmo**.

O .exe é gerado automaticamente pelo GitHub Actions (`.github/workflows/gerar-exe.yml`) a cada
alteração enviada para a branch `main`.

## Versão de linha de comando

### Instalação

```bash
pip install requests beautifulsoup4
```

### Como funciona

O Wayback Machine **não busca por texto**, só por URL. Por isso você informa **onde** procurar
(um site ou caminho) e **o que** procurar (seu apelido, nome ou frases). A ferramenta lista as páginas
arquivadas desse endereço, baixa cada uma e procura os termos, sem diferenciar acentos nem maiúsculas.

### Exemplos

```bash
# todos os tópicos de um fórum, procurando seu apelido
python wayback_busca.py -u "forum.exemplo.com/threads/" -p "meuapelido"

# notícias de um portal entre 2008 e 2012, com nome e uma frase que você lembra
python wayback_busca.py -u "portal.com.br/noticias/" -p "Fulano Silva" "frase que eu escrevi" --de 2008 --ate 2012

# só páginas cuja URL tenha "topic" ou "comment", exigindo as duas palavras
python wayback_busca.py -u "forum.com/" --filtro-url "topic|comment" -p meuapelido futebol --todos

# vários sites de uma vez, e subdomínios com *.
python wayback_busca.py -u "*.forumeiros.com" -u "orkut.com/Community" -p meuapelido
```

### Opções

| opção | o que faz |
|---|---|
| `-u / --url` | site ou prefixo de URL, sem `http://`; pode repetir |
| `-p / --palavras` | termos buscados; use aspas para frases |
| `--todos` | exige todos os termos na mesma página |
| `--de / --ate` | período (ex.: `2009` ou `20090601`) |
| `--filtro-url` | regex que a URL precisa conter |
| `--limite` | máximo de páginas por alvo (padrão 2000; `0` = sem limite) |
| `--todas-versoes` | verifica todas as versões de cada URL, não só a mais recente |
| `--threads`, `--pausa` | velocidade; valores altos geram bloqueio (erro 429) do archive.org |
| `--saida` | nome dos arquivos gerados (`.html`, `.csv`, `.json`) |

## Dicas

- **Comece pela página de perfil**, se o fórum tiver uma (ex.: `forum.com/members/meuapelido`,
  `forum.com/profile.php?u=123`, `forum.com/search.php?author=...`). Ela costuma listar seus posts.
- Use `--filtro-url` para pular páginas que não têm comentários e acelerar bastante a busca.
- Sites grandes têm centenas de milhares de capturas: restrinja o caminho e o período.
- Você pode interromper com Ctrl+C. O que já foi baixado fica em `.cache_wayback/`, então a próxima
  execução pula essas páginas.
- Comentários carregados por JavaScript, como Disqus e Facebook, normalmente não foram arquivados
  junto com a página.
