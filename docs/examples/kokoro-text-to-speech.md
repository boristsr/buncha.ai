# Serve Kokoro text-to-speech through the router, and use it in Home Assistant

Who this is for: you have a router running and a self-hosted [Kokoro](https://github.com/remsky/Kokoro-FastAPI)
voice engine somewhere, and you want Home Assistant's assistant to speak with that voice instead of the
built-in ones. Half of this is on the router, half in Home Assistant; the two halves fail differently, so
the page keeps them apart.

**You end up with:** a router server offering Kokoro's speech models, a Home Assistant TTS entity for one
voice, and an Assist pipeline that speaks with it. Written from a working setup on 2026-11-29.

All names below are placeholders: `router.example.com` is the router, `kokoro-tts` is the server name you
give the engine, `<voice>` is a Kokoro voice slug such as `af_bella`.

---

## The one setting that decides everything

Home Assistant's integration posts the speech request to **exactly the URL you type into its API Endpoint
field**. It does not append anything. So the endpoint is the full route, not the site:

```
https://router.example.com/v1/audio/speech        correct
https://router.example.com                         wrong — the router's root page answers GET only
```

Point it at the root and every request comes back `405 Method Not Allowed`, and the setup screen does not
say so: the key check posts to the same wrong URL, gets a 405 it cannot interpret, logs *"Could not check
the API key … keeping it"*, and saves a configuration that looks fine. This is the single most common way
this setup fails, and §6 has the fix.

## 1. Run Kokoro and check that it answers

```bash
docker run -d --name kokoro-tts -p 8880:8880 ghcr.io/remsky/kokoro-fastapi-cpu:latest
```

The image listens on 8880 inside the container; publish whatever host port you like. A GPU build exists
too, and the router does not care which one you use — it sees the same OpenAI-shaped endpoint either way.

Three checks, run from the machine that will run the engine (or the tunnel agent):

```bash
curl -s http://127.0.0.1:8880/v1/models          # the model list — this is what makes it routable
curl -s http://127.0.0.1:8880/v1/audio/voices    # every installed voicepack
curl -s -X POST http://127.0.0.1:8880/v1/audio/speech \
  -H 'Content-Type: application/json' \
  -d '{"model":"kokoro","input":"Hello from Kokoro.","voice":"<voice>","response_format":"wav"}' \
  -o hello.wav -w 'HTTP %{http_code} %{content_type} %{size_download} bytes\n'
```

Kokoro answers four ids — `tts-1`, `tts-1-hd`, `kokoro`, `gpt-4o-mini-tts`. The first three are aliases of
the same model, and `gpt-4o-mini-tts` is the one that accepts an `instructions` field if you want a
speaking style. `GET /v1/audio/voices` answers `{"voices": […]}` with entries such as `af_bella`; the
prefix is the accent, `af_`/`am_` American English, `bf_`/`bm_` British, plus the voicepacks for other
locales.

## 2. Register the engine with the router

Decide how the router reaches it, then use one of these. `engine_url` is the engine's base **without**
`/v1` — the router appends its own route paths, so `/v1` here becomes `/v1/v1/models`.

**Direct** — the router can dial the engine's address:

```bash
curl -s -X POST -H "Authorization: Bearer $ADMIN_TOKEN" -H 'Content-Type: application/json' \
  https://router.example.com/admin/api/v1/servers \
  -d '{"name":"kokoro-tts","connect_mode":"direct","engine_url":"http://<host>:8880","max_concurrent":2}'
```

**Tunnel** — the engine is behind NAT or you simply do not want it reachable. Create the server, then run
the `docker_command` the response gives you **on the engine's machine**. The `tunnel_token` in that
response is shown once and cannot be read back, so save it or keep the container running:

```bash
curl -s -X POST -H "Authorization: Bearer $ADMIN_TOKEN" -H 'Content-Type: application/json' \
  https://router.example.com/admin/api/v1/servers \
  -d '{"name":"kokoro-tts","connect_mode":"tunnel","engine_url":"http://127.0.0.1:8880","max_concurrent":2}'
```

The tunnel path, the agent image and the invite-code step are [`../tunnel-agent.md`](../tunnel-agent.md).
`max_concurrent` is worth keeping small: a CPU Kokoro serialises generation, and one slot busy on a long
sentence is one slot short for the next announcement.

Confirm it became routable — a tunnel server is not routable until its agent has connected and the first
discovery cycle has finished:

```bash
curl -s -H "Authorization: Bearer $ADMIN_TOKEN" https://router.example.com/admin/api/v1/servers/<id> \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["status"], "routable:", d["routable"], "models:", d["model_count"])'
```

`routable` needs `model_count > 0`, and the model list comes from `GET /v1/models`. Kokoro answers that
route, so this works. An engine that does not answer it stays at `model_count: 0` and never enters
rotation, however healthy it is and however live its tunnel — see §6.

## 3. Mint a client key and prove the router speaks

Home Assistant authenticates to the router with a **client key**, not your admin token. Keys are shown once:

```bash
curl -s -X POST -H "Authorization: Bearer $ADMIN_TOKEN" -H 'Content-Type: application/json' \
  https://router.example.com/admin/api/v1/keys -d '{"name":"home-assistant","priority":"high"}'
```

Then ask the router, not the engine, for audio:

```bash
curl -s -X POST -H "Authorization: Bearer sk-lr-…" -H 'Content-Type: application/json' \
  https://router.example.com/v1/audio/speech \
  -d '{"model":"kokoro","input":"Hello from the router.","voice":"<voice>","response_format":"wav"}' \
  -o hello.wav -w 'HTTP %{http_code} %{content_type} %{size_download} bytes\n'
```

A `200 audio/wav` means the whole path works: the router forwards the audio body byte-for-byte, and
chunked streaming survives a tunnel too — per-sentence PCM streaming from Home Assistant worked over one
(measured 2026-11-29). One measurement of the cost of putting the router in front of a CPU-only engine,
same ~230-character sentence, mp3, 135 KB: **3.58 s direct to the engine, 3.54 s through the router**. The
tunnel is not what makes an announcement slow; the engine is.

Keep the 401 shape in mind, because §4 depends on it: the router checks the key **before** it validates the
body, so a bad key answers `401 invalid_api_key` even on an empty request.

## 4. Add the integration in Home Assistant

Home Assistant needs a custom integration for this — the built-in OpenAI TTS speaks only to OpenAI.
Install **OpenAI TTS & compatible providers** (`sfortis/openai_tts`) through HACS, then
Settings → Devices & Services → Add Integration → *OpenAI TTS*. It requires Home Assistant 2026.9.1 or
newer (measured against 2026.11.3).

The flow asks you to pick a provider. Two of its presets are relevant:

| Preset | What it gives you through the router |
|---|---|
| **Custom / self-hosted (any OpenAI-compatible endpoint)** | You type the endpoint, and the model and voice fields are free text. Nothing to lose, nothing gained. |
| **Kokoro-FastAPI (self-hosted Kokoro)** | Pre-fills `http://localhost:8880/v1/audio/speech`, defaults the model to `kokoro`, and offers `kokoro` / `tts-1` / `tts-1-hd`. It also tries to read your voice list. |

Either one lets you edit the endpoint, so choose whichever model list you prefer and set:

- **API Endpoint** — `https://router.example.com/v1/audio/speech`. The full route; see the top of the page.
- **API Key** — the client key from §3. Paste it **even if you chose the Kokoro preset**: that preset marks
  the key optional because a bare Kokoro has no auth, and the router always requires one. Leave it empty
  and you get `401`.

Then add a profile — one profile is one voice entity — with the model, the voice slug, a speed (0.25–4.0),
and the audio format. `pcm` with streaming on is what an Assist pipeline wants: audio starts before the
sentence is finished.

**The voice dropdown will not be filled.** The integration looks for the voice list beside the speech
route, at `/v1/audio/voices`, and the router does not proxy that route — it answers
`This router does not support /v1/audio/voices`. So type the slug yourself, taken from the engine's own
`GET /v1/audio/voices` in §1. The field accepts values that are not in the list.

## 5. Test it, then make the assistant use it

Say something through the entity, targeting a media player:

```yaml
action: openai_tts.say
target:
  entity_id: media_player.<your_speaker>
data:
  tts_entity: tts.openai_tts_<profile>
  message: "This is the Kokoro voice through the router."
```

Two places to check that it really went out: the player's state goes to `playing` with a
`media_duration`, and the integration's API status sensor (search for `tts_api_status`) reads `ok` with a
first success timestamp. If it reads `auth_failed` or `unknown_error`, §6 has the cause.

Finally, the pipeline. Open the Assist pipeline editor — Settings → **Assist Pipelines**, or search
"pipeline" in Settings on builds that moved it — and set **Text-to-speech** to your entity. Set the TTS
language to match the voice prefix: `en-US` for `af_`/`am_`, `en-GB` for `bf_`/`bm_`. Speech-to-text, the
wake word and the conversation agent are untouched by this, so nothing else about your assistant changes.

If you want to confirm the audio is intelligible rather than merely a valid file, transcribe it back: the
same sentence routed through a speech-to-text engine returned it word for word (measured 2026-11-29).

## 6. When it does not work

| You see | What it means | Do this |
|---|---|---|
| `405 Method Not Allowed`, body `{"detail":"Method Not Allowed"}` | The endpoint is the router's root, not the speech route. This is also why setup reported nothing. | Reconfigure the entry and set the endpoint to `…/v1/audio/speech`. |
| `401 … "Invalid API key"` | No key, a revoked key, or a key from another router. | Mint a new client key and store it on the entry. |
| `404 model_not_found` | The model id is not offered to this key. | Check `GET /v1/models` with the key; use a bare id such as `kokoro`, or the namespaced `kokoro-tts/kokoro`. |
| `400 … "Input contains no speakable text"` | Empty text. Harmless — it is also the answer to the integration's key probe, which means *the key is good*. | Nothing. |
| Speaker plays nothing, status sensor `unknown_error`, log says HTTP 405 | Same as the first row, found at runtime instead of at setup. | Same fix. |
| Voice dropdown empty, or the profile shows one voice | `/v1/audio/voices` is not proxied, so the integration cannot list voices. | Type the slug; take names from the engine directly. |
| The assistant still uses its old voice | The pipeline's TTS engine was never switched; a working TTS entity is not the same as a selected one. | Set it in the pipeline editor. |
| Server stays `routable: false` with `model_count: 0`, tunnel `online` | The engine never answers `GET /v1/models`, so there is no model list to admit. The badge is honest: `status: degraded` while `online: true` means the connection is fine and the model list is missing. | Only an engine that advertises models can be admitted today. Ticket #523 covers engines that cannot; until it lands, front such an engine with something that answers `/v1/models`. |
| `503 queue_full` or `504 queue_timeout` | Every slot on the engine is busy. On a CPU Kokoro this is normal at two or three simultaneous announcements. | Raise `max_concurrent` if the engine really can take more, or move it to a GPU build. |

## 7. What this setup does not give you

- **No voice browsing.** The router proxies `POST /v1/audio/speech` and nothing else under `/v1/audio/` for
  reads: `GET /v1/audio/voices` is not a route it serves. Voice discovery stays a question you ask the
  engine directly.
- **No speech-to-text from the same engine.** `POST /v1/audio/transcriptions` and `/v1/audio/translations`
  are routed, and multipart upload survives the tunnel, but an ASR engine is only routable if it
  advertises `/v1/models` too. Home Assistant's Whisper add-on remains the zero-config path for listening.
- **Per-request audio, not a persistent voice session.** Each announcement is its own request; there is no
  session, and nothing about a voice carries between sentences.
- **Kokoro's own quality knobs.** The router forwards the OpenAI-shaped request as the integration builds
  it. Engine-specific tuning outside `model`, `voice`, `speed`, `response_format` and `instructions` is
  not reachable through this door.
