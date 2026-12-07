# SyncSubr

Porta do [stremio-syncsubs](https://github.com/klvnblst/stremio-syncsubs) para um **add-on de legendas compatível com Nuvio e Stremio**, rodando 24/7 em um VPS.

**Repositório:** https://github.com/viniciusss100/syncsubr

O add-on consulta seus provedores de legenda, descobre qual arquivo de vídeo o player escolheu (via `videoHash` / `filename` / `videoSize`), baixa o áudio desse arquivo, mede o offset com FFmpeg + [ffsubsync](https://github.com/smacke/ffsubsync) e entrega o `.srt` **já deslocado**, pronto para o player.


> **Importante:** um add-on não consegue alterar o `extraSubtitlesDelay` do player como o app original fazia no Stremio Desktop via CDP. A porta entrega uma legenda pré-ajustada. Assim, o resultado é equivalente para offsets constantes, mas não há ajuste fino manual dentro do player, nem sincronia de faixas embutidas.

```
Nuvio ──► add-on SyncSubr ──► provedor de legendas (OpenSubtitles v3, etc.)
                │
                ├──► add-ons de stream (AIOStreams, etc.) → localiza a URL do vídeo
                │
                ├──► FFmpeg (streaming do áudio, com headers do add-on)
                │
                ├──► ffsubsync (VAD + FFT, cache de fala em .npz)
                │
                └──► .srt deslocado (cache em disco)
```

## O que ele entrega

- Lista de legendas agregada de um ou mais add-ons (o padrão é o OpenSubtitles v3).
- Sincronia por offset constante, com os mesmos parâmetros e a mesma lógica estatística do projeto original: Z-score, peak ratio, score mínimo, FPS drift e cache de vetores de fala.
- **Legenda-vs-legenda primeiro:** se o arquivo tem faixas de legenda de texto embutidas, o SyncSubr extrai a melhor referência e alinha a legenda externa contra ela. É mais rápido e costuma acertar releases diferentes. Se não houver legenda embutida ou a confiança for baixa, cai para o alinhamento por áudio.
- Pré-sincronização em segundo plano das legendas preferidas (ex.: `pt-BR`, `pt`, `en`) assim que a lista é aberta, para a legenda abrir rápido.
- Cache de fala por arquivo (`videoHash`), então trocar de legenda no mesmo vídeo leva menos de 1 segundo.
- Reaproveitamento de headers de `behaviorHints.proxyHeaders.request` do add-on de stream (`Authorization`, `Referer`, `Cookie`, `User-Agent`, `x-*`).
- Painel web para configuração, testes, sincronização manual e histórico.
- Token na URL, sem contas, sem telemetria e sem APIs pagas.

## Requisitos

- Docker + Docker Compose (imagem `python:3.12-slim` + FFmpeg).
- Um add-on de streams acessível pelo servidor, de preferência o mesmo usado no Nuvio (AIOStreams, Torrentio, etc.).
- Um hostname público apontando para o VPS (NPM, Cloudflare Tunnel, etc.) para instalar no Nuvio.

## Subir o serviço

```bash
git clone https://github.com/viniciusss100/syncsubr.git
cd syncsubr
cp .env.example .env
# edite .env (URL pública, token opcional e SYNCSUBR_STREAM_ADDONS)
docker compose up -d --build
docker logs -f syncsubr
```

Se o projeto já estiver no servidor, atualize com `git pull` e `docker compose up -d --build`.

O container escuta em `7005`; no host ele é publicado em `7006` por padrão (ajuste `PORT` no `.env`). Ele entra na rede Docker `proxy` com o alias `syncsubr`. O token é gerado no primeiro start e fica em `data/config.json`; o log mostra a URL do painel e do manifest.

### Publicar no Nginx Proxy Manager

Crie um **Proxy Host**:

- Domain: `syncsubr.seudominio.com` (ajuste no `.env`)
- Scheme: `http`
- Forward Hostname: `syncsubr`
- Forward Port: `7005`
- Websockets: on
- Block Common Exploits: on
- Access List: pública (o token protege)

Depois gere o certificado Let's Encrypt no NPM e confirme que `SYNCSUBR_PUBLIC_URL` no `.env` é exatamente `https://syncsubr.seudominio.com`.

Enquanto estiver em HTTP, a URL completa (com token) funciona, mas trate-a como senha.


## Usar no Nuvio

1. Abra `https://syncsubr.seudominio.com/?token=SEU_TOKEN` e configure:
   - **Add-ons de legendas**: um manifest por linha. Padrão: `https://opensubtitles-v3.strem.io/manifest.json`.
   - **Idiomas preferidos**: ordem de pré-sincronização, ex.: `pt-BR, pt, pob, en`.
   - **Add-ons de streams**: não ficam no painel. Defina `SYNCSUBR_STREAM_ADDONS` no `.env` com a URL do manifest do AIOStreams (ou várias, separadas por vírgula) e reinicie o container. Sem isso, o SyncSubr não localiza o áudio e devolve a legenda original..
2. Copie a **URL do add-on** mostrada no topo do painel.
3. No Nuvio: **Configurações → Add-ons → Instalar** e cole a URL.
4. Ao reproduzir um título, escolha uma legenda que comece com **`SyncSubr · ...`**. A lista já vem agregada dos provedores configurados.
5. Na primeira vez a legenda pode abrir alguns segundos depois (ou abrir a original e sincronizar na próxima seleção). Nas próximas, o cache de fala torna tudo quase instantâneo.

> Dica: desative outros add-ons de legenda se quiser evitar entradas duplicadas. O SyncSubr já agrega os provedores configurados.

## Como o áudio é localizado

O protocolo de add-ons não envia a URL do stream para o add-on de legendas. O Nuvio envia apenas `videoHash`, `videoSize` e `filename` do arquivo selecionado. O SyncSubr então consulta os add-ons de stream configurados para o mesmo `type/id` e escolhe o stream com:

1. mesmo `videoHash` (sinal mais forte);
2. mesmo `filename`;
3. mesmo `videoSize` (com tolerância pequena).

Por isso é importante configurar o mesmo add-on de stream que o Nuvio usa. Se o arquivo vier de outro add-on, o SyncSubr não encontra o áudio e entrega a legenda sem alteração, marcando o motivo no histórico.

## Configuração

| Campo | Padrão | Função |
|---|---|---|
| `public_base_url` | vazio | URL pública; vazio detecta pelos headers do proxy |
| `token` | gerado | Token do add-on (também pode vir de `SYNCSUBR_TOKEN`) |
| `subtitle_addons` | OpenSubtitles v3 | Provedores de legenda consultados |
| `SYNCSUBR_STREAM_ADDONS` (env) | vazio | Add-ons usados só para localizar a URL/áudio; **não aparece no painel** |
| `preferred_languages` | `pt-BR, pt, pob, en, eng` | Ordem de pré-sincronização |
| `max_candidates` | `80` | Limite de legendas na lista |
| `prewarm_candidates` | `2` | Quantas legendas pré-sincronizar ao abrir a lista |
| `sync_wait_seconds` | `12` | Espera máxima no download da legenda |
| `max_concurrent_jobs` | `2` | Workers de sincronização (requer reiniciar o container) |
| `stream_cache_minutes` | `20` | Validade da lista de streams |
| `audio_stream` | `a:0` | Faixa de áudio usada como referência |
| `max_offset_seconds` | `120` | Offset máximo aceito |
| `sample_duration_seconds` | `600` | Áudio máximo analisado por job |
| `min_zscore` | `4.2` | Confiança mínima (Z-score) |
| `min_peak_ratio` | `1.55` | Separação mínima do segundo pico |
| `min_score` | `400` | Piso de correlação |
| `min_speech_seconds` | `10` | Fala mínima detectada |
| `prefer_embedded_subtitles` | `true` | Tentar legenda embutida como referência antes do áudio |
| `wall_budget_seconds` | `22` | Limite de tempo por alinhamento |
| `stall_timeout_seconds` | `3.5` | Timeout de buffering do stream |
| `speech_cache_max_entries` | `50` | Entradas de cache `.npz` |
| `job_ttl_hours` | `72` | Retenção de jobs/arquivos |

Variáveis de ambiente têm prioridade sobre o painel: `SYNCSUBR_PUBLIC_URL`, `SYNCSUBR_TOKEN`, `SYNCSUBR_SUBTITLE_ADDONS`, `SYNCSUBR_STREAM_ADDONS`, `SYNCSUBR_LANGUAGES`, `SYNCSUBR_CONCURRENCY`, `SYNCSUBR_SYNC_WAIT`.

## API

| Método | Rota | Função |
|---|---|---|
| GET | `/health` | Status |
| GET | `/{token}/manifest.json` | Manifest do add-on |
| GET | `/{token}/subtitles/{type}/{id}.json` | Lista de legendas |
| GET | `/{token}/subtitles/{type}/{id}/{extras}.json` | Lista com `videoHash`/`videoSize`/`filename` |
| GET | `/{token}/sync/{sync_id}.srt` | Legenda sincronizada (ou original enquanto processa) |
| GET | `/api/config` | Configuração (requer `X-Token`) |
| POST | `/api/config` | Salvar configuração |
| POST | `/api/test/subtitles` | Testar provedores |
| POST | `/api/test/streams` | Testar localização do áudio |
| POST | `/api/sync` | Sincronização manual |
| GET | `/api/jobs` | Histórico |
| POST | `/api/jobs/{id}/retry` | Reprocessar |
| DELETE | `/api/jobs/{id}` | Excluir job/arquivos |
| GET | `/api/stats` | Estatísticas e cache |
| POST | `/api/cache/clear` | Limpar cache de streams/fala |

Rotas `/api` aceitam `X-Token` ou `?token=`. As rotas do add-on usam o token no caminho.

## Diagnóstico rápido

| Motivo no painel | Significado | O que fazer |
|---|---|---|
| Lista vazia / 0 candidatos | O provedor de legendas não tem legenda para aquele título/idioma. | Adicione outro provedor no painel; a legenda que aparecer na TV veio de outro add-on ou do arquivo. |
| `media-not-found` | O add-on de streams do `.env` não devolveu o arquivo escolhido. | Use no `.env` o mesmo AIOStreams/perfil do Nuvio; se tiver vários perfis, separe as URLs por vírgula. |
| `media-placeholder` / `no-audio` | O link do debrid caiu num placeholder sem áudio (ex.: vídeo de erro de ~2 min). | Escolha outra fonte; o SyncSubr tenta uma release menor para obter legendas embutidas antes de desistir. |
| `insufficient-speech` | O áudio tem pouca fala detectável no trecho analisado. | Aumente `sample_duration_seconds` ou escolha uma fonte com áudio original. |
| `low-confidence` | A legenda é de outra edição/corte ou o áudio não bate. | Escolha outra legenda; o add-on não aplica offset duvidoso. |
| `offset-out-of-range` | O offset passou do limite configurado. | Confira a legenda ou aumente `max_offset_seconds`. |

## Limitações

- **Offset constante apenas:** não corrige cortes no meio do filme, anúncios ou FPS diferente. O FPS drift é detectado e o job é marcado como falha (`fps-drift-mismatch`) em vez de aplicar uma correção arriscada.
- **Precisa do add-on de stream:** o protocolo não expõe a URL do vídeo. Sem um add-on de stream configurado e correspondente ao arquivo escolhido, não há como extrair o áudio. O add-on de streams precisa retornar `url` HTTP(S) direta; streams só com `infoHash`, magnet ou `externalUrl` são ignorados.
- **Legendas embutidas:** o add-on só sincroniza as legendas que ele mesmo lista. Faixas embutidas no MKV não aparecem como opção, mas são usadas como referência para sincronizar a legenda externa.
- **Referência embutida ruim:** se a única faixa embutida for forçada, de comentário ou incompleta, o alinhamento legenda-vs-legenda é rejeitado e o add-on tenta o áudio.
- **ASS/SSA:** são convertidas para SRT (o estilo é perdido), porque o player recebe um `.srt`.
- **Primeira execução:** pode levar de 5 a 25 segundos (streaming do áudio). O cache de fala e a pré-sincronização reduzem isso.
- **Links de debrid expiram:** se o áudio falhar, o job marca `media-not-found`; abra a lista de novo para renovar o cache de streams.
- **O Nuvio já tem AutoSync local:** este add-on é útil para centralizar o processamento no VPS, funcionar em clientes sem esse recurso e usar a mesma legenda ajustada em vários dispositivos. Se você usar o AutoSync do próprio Nuvio sobre uma legenda do SyncSubr, desative-o para não aplicar dois deslocamentos.

## Privacidade e segurança

- Nenhum áudio é armazenado: apenas os vetores de fala (`.npz`) e as legendas processadas.
- Sem telemetria, contas ou chaves de API.
- O token protege o manifest, as legendas e o painel. Não divulgue a URL completa.
- **A URL do AIOStreams é uma credencial:** ela contém um token assinado que dá acesso à configuração do AIO e aos serviços de debrid. Por isso ela é lida somente de `SYNCSUBR_STREAM_ADDONS` (`.env`, permissão `600`) e nunca é devolvida pelo painel/API nem gravada em `data/config.json`. O painel mostra apenas a quantidade de add-ons configurados. Não faça commit do `.env`.
- Logs de `httpx` são silenciados e o access log do Uvicorn é desativado para não registrar tokens do caminho.
- URLs de mídia não são exibidas no painel; erros e detalhes de jobs são sanitizados antes de serem gravados.
- Para AIOStreams na rede Docker `proxy`, prefira a URL interna (`http://aiostreams:3054/stremio/...`) em vez do domínio público: evita exposição e reduz latência.
- O servidor precisa acessar seus add-ons (inclusive os internos da rede `proxy`) e as URLs de mídia do debrid.

## Estrutura

```
app/
  main.py        FastAPI, add-on, painel, API
  upstream.py    clientes de add-ons e matching de streams
  jobs.py        fila, FFmpeg/ffsubsync, cache, deslocamento
  aligner.py     alinhador (baseado no stremio-syncsubs, MIT)
  subtitles.py   decodificação, normalização, SRT, ASS, shift
  db.py          SQLite (jobs + cache de streams)
  config.py      configuração
static/          painel web
data/            config, SQLite, legendas e cache de fala
tests/           testes unitários
```

## Testes

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt pytest
PYTHONPATH=. .venv/bin/python -m pytest -q tests
```

## Créditos e licença

- Baseado em [klvnblst/stremio-syncsubs](https://github.com/klvnblst/stremio-syncsubs) (MIT), especialmente `aligner.py` e a lógica de normalização/filtragem.
- Usa [ffsubsync](https://github.com/smacke/ffsubsync) (MIT) e FFmpeg.
- Licença MIT. Consulte `LICENSE`.

Projeto independente, sem vínculo com Stremio, Nuvio ou provedores de legendas. Use apenas com conteúdo que você tem o direito de acessar.
