# Стриминг ответа чата (SSE) — справочник (on-demand)

Открывать ДО правок в `backend/apps/ai_agent/views.py` (`event_stream`, `perform_content_negotiation`), `services/agent.py` (`process_message_stream`), `frontend/components/ChatWidget.tsx` (парсер SSE), `next.config.js`, `nginx/nginx.conf` и при диагностике «ответ не стримится / 406 / буферизация / обрезан на 30s».

Перенесено из `QWEN.md` (раздел «Стриминг ответа (SSE)»). Тексты — дословные, номера ловушек — из исходного списка `QWEN.md`. Смежные темы: раунды инструментов и обрезка потолком — `docs/ai-chat.md`, потоковая озвучка — `docs/tts-spec.md`.

---

## Стриминг ответа (SSE)

Чат стримится через `POST /api/chat/message/stream/` (обычный JSON-эндпоинт сохранён для совместимости). События: `meta` (slug активной персоны; повторяется после `activate_module`) → `delta` (фрагменты текста) → `done` (авторитетный итоговый текст, slug, токены, `truncated`, message_id); `error` при сбое. Генератор `AIAgent.process_message_stream` стримит текст всех раундов, включая инструментальные (`visible_parts` — текст раунда не затирается следующим; раньше он терялся, и `done.text` в `ChatWidget` перезаписывал уже напечатанное); история и сообщение сохраняются даже при обрыве клиента (finally). `ChatWidget` парсит SSE вручную (fetch + ReadableStream, EventSource не умеет POST), батчит рендер ~60мс. TTS потоковый: `createTTSChunker` на лету вырезает законченные предложения (150–450 знаков; лимит эндпоинта — 500/запрос), очередь синтезирует и играет их с prefetch следующего во время воспроизведения — голос сопровождает текст, не дожидаясь `done`; markdown очищается, код-блоки не режутся посередине; модель и голоса не менять. Обязательные детали: заголовки `Cache-Control: no-cache, no-transform` (обход compression-мидлвари Next) + `X-Accel-Buffering: no`; nginx `/api/chat/` — `proxy_buffering off`; в DRF-вьюхе override `perform_content_negotiation` (иначе `Accept: text/event-stream` → 406). **`stream_options.include_usage` не ставить** — RouterAI с ним буферизует весь ответ (TTFT 15,8с против ~1с); usage приходит в финальном чанке по умолчанию.


## Ловушки (номера — из исходного списка QWEN.md)

**Ловушка 7.** Дефолтный proxyTimeout Next (30s) режет чат → 500; стоит 180000.

**Ловушка 11.** `stream_options.include_usage` в стриме RouterAI → буферизация всего ответа (TTFT 15,8с против ~1с); usage и так приходит в финальном чанке.

**Ловушка 12.** SSE в DRF: `Accept: text/event-stream` → 406 без override `perform_content_negotiation`; без `no-transform` в Cache-Control Next-прокси буферизует стрим.

**Ловушка 17.** «СИНТЕЗ ОТВЕТА...» висит долго (инцидент 2026-11-21) — RouterAI пилит латентностью (раунд, что обычно за 2–10 с, тянется на 60–120+ с), а OpenAI SDK без явного таймаута ждёт дефолтные 600 с. Лечится `ROUTERAI_TIMEOUT` (дефолт 180 с, `httpx.Timeout(180, connect=10)` в `RouterAIClient`) — зависший раунд падает с 503/ошибкой стрима, а не висит 10 минут. Сам runserver уже многопоточный по умолчанию (`--nothreading` его отключает; флага `--threaded` НЕТ — не добавлять).

