# RAG, pgvector и RouterAI festchuk — справочник (on-demand)

Открывать ДО правок в `backend/apps/ai_agent/services/rag.py`, `services/router_ai.py`, `services/context7.py`, `services/budget.py`, `models.py` (`DocumentEmbedding`, `LegalDocument`), Celery-задач эмбеддингов, `config/settings.py` (AI-блок), `.env` с `ROUTERAI_*`/`CONTEXT7_*`/`REDIS_*`, и при командах `seed_legal_docs` / `sync_*`.

Перенесено из `QWEN.md` (раздел «RAG и RouterAI»). Тексты — дословные, номера ловушек — из исходного списка `QWEN.md`. Смежные темы: legal-RAG и ПДн — `docs/privacy-152.md`, стрим и таймауты ответа — `docs/sse-streaming.md`.

---

## RAG и RouterAI

- `DocumentEmbedding` (pgvector, 1024d), чанки ~800 символов, top-3 (`RAG_TOP_K`). Вектор запроса кэшируется в Redis (`rag:qemb:{md5}`, TTL 1ч) — защита от всплесков латентности embeddings. Эмбеддинги генерируют Celery-задачи: `sync_project_readme`, `generate_post_embeddings`, `sync_all_projects_readme` (beat: ежедневно).
- RouterAI base URL — `https://routerai.ru/api/v1` (хост `api.routerai.ru` не резолвится с хоста).
- Источники RAG: `project` (README), `blog_post` (статьи) и `legal` — текст 152-ФЗ (ред. от 26.07.2026, 221 чанок) в модели `LegalDocument` (Admin → Нормативные документы; bootstrap строки из `apps/ai_agent/legal/fz_152_2026.txt` через `seed_legal_docs` — повторный запуск НЕ затирает Admin-правки). RAG-индекс обновляется ЯВНО экшеном «Проиндексировать в RAG» → Celery `embed_legal_document` (неактивный документ — чанки удаляются), не по сохранению (платные эмбеддинги). Поиск глобальный (без фильтра по типу) — юридические запросы сами поднимают legal-чанки в top-3. SKILL QUANTUM SHIELD обязывает отвечать по ПДн/152-ФЗ из этого контекста, цитировать только статьи, реально присутствующие в контексте, и оговаривать дату редакции; при смене текста/редакции в Admin дату в SKILL менять тоже (точечная синхронизация).
- LLM: qwen3.7-plus с `reasoning off` (`ROUTERAI_LLM_REASONING_ENABLED=false`) — в 3–9 раз быстрее и в 3–7 раз дешевле, качество на задачах портфолио не страдает; потолок `ROUTERAI_LLM_MAX_TOKENS=500` (≈1200 знаков — компактный ответ, решение 2026-11-29; развёрнутый материал отдаётся частями).
- Суточный бюджет LLM (circuit breaker): `services/budget.py` — глобальные счётчики в Redis `stats:routerai:daily:{UTC-дата}:requests` / `:tokens` (TTL 48ч), лимиты из env `ROUTERAI_DAILY_MAX_REQUESTS` (1000) / `ROUTERAI_DAILY_MAX_TOKENS` (5M) — троттлинг per-IP не защищает от распределённого флуда. Пре-флайт-проверка в обеих chat-вьюхах → 429 с локализованным текстом; `claim_request()` и `record_tokens()` — в `AIAgent.process_message/process_message_stream`. Счётчики читаются `redis-cli`.
- TTS: имена голосов специфичны для провайдера — `google/gemini-*-tts` принимают Gemini-имена (Puck/Zephyr/Charon/…), `minimax/speech-*` — OpenAI (alloy/nova/echo). Неверное имя → 400. Google TTS всегда отдаёт WAV. Голос модуля — `AgentModule.tts_voice`, глобальный — `ROUTERAI_TTS_VOICE`. Формат `wav` обязателен (дефолт SDK — raw PCM, браузер не играет).
- STT: multipart обязан содержать имя файла, иначе 400.
- Context7 — REST v1 (`CONTEXT7_BASE_URL=https://context7.com/api/v1`), используется модульными агентами для актуальной документации; доки кэшируются в Redis по topic (`CONTEXT7_CACHE_TTL`, 6ч). Темы на модуль — `CONTEXT7_MODULE_TOPICS` (JSON slug→тема, пусто = дефолты из кода: hyper-drive=Django 5, neural-sync=LangChain, omni-vision=Next.js, quantum-shield=Django); после правки `.env` — `--force-recreate backend`. Смежные библиотеки, не покрытые темой модуля, агент запрашивает сам инструментом `fetch_context7_docs(topic)` (такой же лимит 800 токенов и кэш).


## Ловушки (номера — из исходного списка QWEN.md)

**Ловушка 4.** `api.routerai.ru` не резолвится → «Connection error»; base URL `routerai.ru/api/v1`.

**Ловушка 9.** RAG молча не работает без миграции pgvector (`CREATE EXTENSION vector`, колонка embedding 1024d) и пересоздания контейнеров после правок `.env` (`env_file` читается только при create).

**Ловушка 16.** Redis — критичное хранилище чата: вытеснение только `volatile-lru` (ключи с TTL). Не переключать на `allkeys-lru`: ключи брокера Celery (DB1) без TTL вытеснялись бы молча — потеря задач. `maxmemory` (`REDIS_MAXMEMORY`, дефолт 256mb) ограничивает RAM, а не диск: AOF живёт в томе `redis_data`, disk-full (инцидент 2026-11-19) всё так же рвёт записи.

