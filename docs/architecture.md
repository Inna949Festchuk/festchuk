# Архитектура festchuk — справочник (on-demand)

Открывать ДО правок, которые затрагивают: дерево репозитория, связку Backend + Frontend + БД, модели/сериализаторы DRF, `next.config.js`, `config/urls.py`, `config/middleware.py`, троттлинг, media-URL, i18n-контракты (`*_ru`/`*_en`).

Перенесено из `QWEN.md` (разделы «Структура», «Прокси frontend → backend», «API полностью анонимный», «i18n»). Тексты — дословные, номера ловушек — из исходного списка `QWEN.md`. Смежные темы: чат и роутинг — `docs/ai-chat.md`, стрим — `docs/sse-streaming.md`, RAG/RouterAI — `docs/rag-routerai.md`, ПДн — `docs/privacy-152.md`, запуск и проверки — `docs/dev-workflow.md`.

---

## Структура

```
festchuk/
├── backend/
│   ├── apps/
│   │   ├── core/        # health check, management-команды seed_*
│   │   ├── projects/    # Project, API, лайки/просмотры, GitHub-синк
│   │   ├── blog/        # Post, Markdown, TTS статей, Хабр-синк
│   │   ├── analytics/   # анонимные лайки/просмотры (Redis, IP-hash, TTL 24ч)
│   │   └── ai_agent/    # RAG, чат, STT/TTS, модули агентов, Celery tasks
│   │       ├── services/  # agent.py, routing.py, rag.py, router_ai.py, context7.py,
│   │       │              # session.py (Redis-сессии), pii.py (PII-маскер), budget.py
│   │       ├── skills/    # SKILL_*.md — персоны-промпты модулей (seed_modules → БД)
│   │       ├── legal/     # fz_152_2026.txt — исходный текст 152-ФЗ; bootstrap LegalDocument (Admin), seed_legal_docs
│   │       ├── management/ # seed_legal_docs — эмбеддинги 152-ФЗ в pgvector
│   │       └── tests/     # unit-тесты PII-маскера (pytest, без БД)
│   ├── config/          # settings, urls, celery, middleware, throttling, wsgi/asgi
│   ├── logs/django.log  # файловый лог (рантайм-артефакт)
│   └── requirements.txt
├── frontend/
│   ├── app/[locale]/    # страницы: главная, projects, blog, contacts, privacy, modules/[slug]
│   ├── components/      # Header, Footer, ChatWidget, CyberMusicPlayer, Cityscape,
│   │                    # AgentVideoCard, HudBottomGuard, LanguageSwitcher, Hologram, Odometer
│   ├── lib/             # ttsText.ts, ttsChunker.ts — чистые функции TTS (текст,
│   │                    # нарезка кусков); гоняются в node через tsc → require
│   ├── i18n/            # routing/request/navigation (next-intl)
│   ├── messages/        # ru.json, en.json — ВСЕ пользовательские строки
│   ├── middleware.ts    # locale-редиректы
│   └── next.config.js   # rewrite /api/* → backend, trailingSlash, proxyTimeout
├── nginx/nginx.conf     # только prod
├── docker-compose.yml       # production (gunicorn, nginx, без volume mounts кода)
├── docker-compose.dev.yml   # development (volume mounts, runserver, next dev)
└── .env.example             # ТОЛЬКО плейсхолдеры, реальные ключи не коммитить
```


## Прокси frontend → backend (ловушки)

- Браузер ходит в Next.js `/api/*`, Next rewrite проксирует на `API_PROXY_TARGET` (в Docker — `http://backend:8000`, НЕ localhost). Таймаут прокси `experimental.proxyTimeout: 180000` — чат с RAG отвечает дольше дефолтных 30s.
- `trailingSlash: true` в next.config + `config.middleware.ApiTrailingSlashMiddleware` в Django (дописывает слэш на месте, без 301) — иначе петля редиректов Next 308 ↔ Django APPEND_SLASH 301. Не ломать эту пару.
- `API_BASE_URL` (env) задаёт абсолютный base для media-URL в ответах API: backend видит только внутренние Host (`backend:8000`), браузер их не резолвит.

## API полностью анонимный

`DEFAULT_AUTHENTICATION_CLASSES = ()` намеренно: SessionAuthentication при залогиненной Django-админке включал бы CSRF на POST, и SPA без X-CSRFToken получала бы 403 на чате/STT. Не возвращать session-auth «для удобства». Троттлинг — `config.throttling.ClientIPAnonRateThrottle` по реальному IP (приватные/Docker-адреса доверены всегда, публичные прокси — через `TRUSTED_PROXY_IPS`). Ставки из env: anon 2000/h, write 120/h, chat/stt 30/h, tts 120/h (кусочный синтез — несколько запросов на ответ). В dev весь трафик идёт через rewrite Next без X-Forwarded-For — anon-бакет общий на весь сайт. Лайки/просмотры: дедупликация в `AnalyticsService` (Redis-ключ по солённому хэшу IP + объект, TTL 24ч); вьюхи `like`/`view` после апдейта F() делают `refresh_from_db()` (иначе устаревший счётчик в ответе); API отдаёт `has_liked` в сериализаторах — фронтенд закрашивает сердечко и +1 к счётчику только на 200, не на 429. Просмотры страниц учитываются фронтендом вызовом `/view/` на детальных страницах.

## i18n

next-intl, URL-префиксы `/ru` `/en` (localePrefix always, default ru). Модели — поля `*_ru`/`*_en` с фоллбеком на RU через `get_field(field, lang)`; API принимает `?lang=ru|en`; чат получает `lang`. EN-поля в БД пусты — пользователь заполняет их через Admin, не ожидать EN-контента. Новые пользовательские строки добавлять ОБА файла: `messages/ru.json` и `messages/en.json`.


## Ловушки (номера — из исходного списка QWEN.md)

**Ловушка 2.** Next rewrite ↔ Django APPEND_SLASH → 301-петля; слэш-мидлварь + trailingSlash обязательны.

**Ловушка 3.** SessionAuthentication в DRF → 403 на POST при открытой админке; auth классы пусты намеренно.

**Ловушка 8.** Media-URL без `API_BASE_URL` указывают на `backend:8000` — браузер не открывает.

