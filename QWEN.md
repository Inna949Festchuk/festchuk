# QWEN.md — festchuk (Feshchuk Portfolio)

## Роль и правила исполнения (Executor Mode)

Ты — строгий исполнитель задач по заранее составленному плану.

### Основные правила

1. **Источник задач:** Всегда сверяйся с файлом `PLAN.md` в корне проекта. Выполняй ТОЛЬКО тот шаг, который указан в текущем запросе. Не забегай вперед и не меняй архитектуру без прямого указания.
2. **Полнота кода:** Пиши код файлов и функций целиком и с докстринами на русском языке. Категорически запрещено использовать заглушки и сокращения вроде `// остальной код без изменений`, `...` или `// TODO: реализовать логику`. Для Python: соблюдай PEP 8 и перед завершением задачи обязательно прогоняй flake8 по изменённым файлам. Для JS / JSX / TS / TSX: перед завершением задачи обязательно прогоняй npm run lint (или npx eslint по изменённым файлам) и исправляй все ошибки линтера.
3. **Минимальный дифф:** Изменяй только те файлы и строки, которые прямо относятся к текущему шагу плана. Не проводи попутный рефакторинг соседнего кода.
4. **Чекинг прогресса:** После успешного выполнения шага и проверки, что код не сломан, обнови файл `PLAN.md`, заменив `[ ]` на `[x]` у выполненного пункта.
5. **Остановка при проблемах:** Если для выполнения шага не хватает данных или возникает ошибка, которую не удается решить за 2 попытки, остановись, опиши проблему и предложи передать её на уровень планирования.

_(Блок обязателен в начале каждого нового QWEN.md.)_

Инструкционный контекст для работы с репозиторием. Документация и комментарии в коде ведутся на русском языке.
_(Объединённый стандарт для Qwen Code CLI, AGENTS.md и IDE-агентов в контекстном окне 120k)._

При проверке через `Playwright MCP` используй только текстовые снимки (`browser_snapshot`) и JS-проверки (`browser_evaluate`). Не вызывай `browser_take_screenshot`, чтобы не переполнять контекст

## Красные линии (не нарушать без прямого указания)

Эти инварианты держат работоспособность связки; их поломка стоит часов отладки. Подробности — в справочнике из таблицы «Справочники по требованию».

1. `trailingSlash: true` в `frontend/next.config.js` + `config.middleware.ApiTrailingSlashMiddleware` в Django — пара обязательна, иначе 301-петля Next ↔ `APPEND_SLASH`.
2. `DEFAULT_AUTHENTICATION_CLASSES = ()` в DRF намеренно пусты: session-auth при открытой админке включает CSRF и даёт 403 на POST чата/STT.
3. RouterAI base URL — `https://routerai.ru/api/v1` (хост `api.routerai.ru` не резолвится).
4. `seed_modules` — `update_or_create`: каждый прогон затирает ВСЕ поля всех `AgentModule`, включая правки Admin. Точечные правки — через `manage.py shell`.
5. `npx tsc --noEmit` — только внутри контейнера frontend (на хосте EACCES на `tsconfig.tsbuildinfo`).
6. Redis: политика вытеснения только `volatile-lru` — при `allkeys-lru` молча теряются ключи брокера Celery (без TTL).
7. Правки `.env` требуют `up -d --force-recreate` затронутых сервисов (`env_file` читается только при создании контейнера).
8. В LLM-стриме не ставить `stream_options.include_usage` — RouterAI буферизует весь ответ (TTFT 15,8с против ~1с).
9. Служебная пометка истории (`PART_NOTE`/`TRUNCATION_NOTE`) живёт только отдельным полем `note` Redis-записи и приходит модели отдельным `role='system'` сообщением; в теле assistant-реплики её быть не должно — модель цитирует её дословно и целый ответ начинает объявлять себя незаконченным. Эхо режется `_strip_service_notes` (бэкенд) и `stripServiceNotes` (фронт) ДО реза маркера части; по процитированной пометке флаг `truncated` не менять.

## Обзор проекта

Персональный сайт-портфолио Константина Фестчука («Feshchuk») с интегрированным AI-ассистентом. Строго тёмная киберпанк-тема (без переключения на светлую). Monorepo: Next.js-фронтенд + Django-бэкенд + PostgreSQL/pgvector + Redis + Celery + Nginx, всё запускается через Docker Compose.

Основные возможности: портфолио проектов (Bento Grid, README из GitHub), блог (Markdown, статьи с Хабра), AI-чат с RAG и Function Calling, голосовой ввод (STT) и озвучка (TTS), i18n RU/EN, анонимные лайки/просмотры.

## Стек

| Слой       | Технологии                                                                                                                                                                                                                                  |
| ---------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Frontend   | Next.js 14.2 (App Router, `output: 'standalone'`), TypeScript, Tailwind CSS, Framer Motion, react-markdown + remark-gfm + rehype-highlight, next-intl, axios                                                                                |
| Backend    | Python 3.12, Django 5.0, DRF, Celery + django-celery-beat, Channels/Daphne                                                                                                                                                                  |
| БД         | PostgreSQL 15 + pgvector (образ `pgvector/pgvector:pg15`), эмбеддинги 1024d                                                                                                                                                                 |
| Кэш/брокер | Redis 7 (кэш DB0, брокер DB1, результаты DB2)                                                                                                                                                                                               |
| AI         | RouterAI (`https://routerai.ru/api/v1`, OpenAI-совместимый): LLM qwen3.7-plus (reasoning off), эмбеддинги bge-m3, TTS google/gemini-\*-tts (голос Puck), STT whisper-large-v3-turbo; Context7 REST v1 для актуальной документации библиотек |
| Инфра      | Docker Compose (dev и prod), Nginx (prod: reverse proxy, rate limiting, static/media)                                                                                                                                                       |

## Протокол работы агента (оптимизация под контекст 120k)

Чтобы не переполнять контекстное окно и сохранять высокую скорость работы (prefill):

1. **Точечное чтение файлов:** Не загружай крупные файлы целиком. Сначала ищи нужные символы/строки через поиск (`grep` / `rg`) и читай только релевантные диапазоны строк.
2. **Жёсткие исключения при сканировании:** Никогда не читай и не индексируй:
   - `backup_*.sql` (дампы БД)
   - `backend/logs/django.log` целиком (читай только последние `tail -n 50` строк при отладке)
   - `backend/media/`, `backend/static/`, `backend/celerybeat-schedule`, `nginx/ssl/`
   - `frontend/node_modules/`, `frontend/.next/`, `frontend/tsconfig.tsbuildinfo`, `frontend/package-lock.json`
3. **План перед правкой:** Если задача затрагивает >2 файлов или связку Backend + Frontend + БД, сначала сформулируй краткий план изменений, затем вноси правки пошагово.
4. **Синхронизация Fullstack-контрактов:** При изменении полей в Django-моделях (`models.py`) или DRF-сериализаторах (`serializers.py`) обязательно проверь и обнови соответствующие TypeScript-интерфейсы и вызовы API во `frontend/`.
5. **Автономная верификация:** После каждой кодовой правки прогоняй профильные проверки (`manage.py check`, `pytest`, `npx tsc --noEmit` в контейнере) и убирай временный отладочный мусор.

## Справочники по требованию (docs/)

Архитектурные детали, схемы API и длинные инструкции вынесены из этого файла в `docs/`. **Они НЕ загружаются автоматически — читай только тот справочник, который относится к текущему шагу, и только точечно** (`read_file` с `offset`/`limit` либо `grep` по нужному символу; целиком не открывать). Если шаг не касается темы справочника — не открывай его вовсе.

В путях ниже НЕ ставить `@`: префикс `@` в QWEN.md означает эager-импорт файла в контекст каждой сессии, то есть обнуляет смысл выноса.

| Что делаю (шаг)                                                                                                                                        | Какой справочник открыть ДО правок |
| ------------------------------------------------------------------------------------------------------------------------------------------------------ | ---------------------------------- |
| Структура репозитория, Next↔Django-прокси, `trailingSlash`, DRF-аутентификация/троттлинг, лайки/просмотры, i18n-фоллбеки                               | `docs/architecture.md`             |
| AI-модули и персоны, роутинг (`routing.py`, `routing_keywords`), анонсы передачи диалога, `seed_modules`, длинные ответы / «Продолжить» / маркер части | `docs/ai-chat.md`                  |
| Фронтенд и TTS/STT: озвучка, `lib/ttsText.ts` / `lib/ttsChunker.ts`, язык речи, голоса модулей                                                         | `docs/tts-spec.md`                 |
| Стрим чата: SSE-события, `views.py` (`event_stream`), `ChatWidget`-парсер, nginx/`Cache-Control`, 406/буферизация/таймауты                             | `docs/sse-streaming.md`            |
| RAG и pgvector, `DocumentEmbedding`/`LegalDocument`, RouterAI (LLM/эмбеддинги/TTS/STT), Context7, суточный бюджет                                      | `docs/rag-routerai.md`             |
| ПДн и 152-ФЗ: `pii.py`, Redis-сессии, `CHAT_RETENTION_HOURS`, `DELETE /api/chat/session/`, страница `/privacy`                                         | `docs/privacy-152.md`              |
| Пересборка/пересоздание контейнеров, `restart` vs `rebuild`, прогоны проверок, отладка по логам, `seed_portfolio`                                      | `docs/dev-workflow.md`             |

При пересечении тем открывай несколько справочников, но только релевантные абзацы. Номера «Ловушка N» в справочниках — из исходного списка `QWEN.md` и совпадают между файлами.

## Краткая структура

- `backend/apps/{core,projects,blog,analytics,ai_agent}` — `ai_agent/services/` (agent, routing, rag, router*ai, context7, session, pii, budget), `skills/SKILL*\*.md`, `legal/`, `management/`, `tests/`; `backend/config/` — settings, urls, celery, middleware, throttling.
- `frontend/` — `app/[locale]/` (главная, projects, blog, contacts, privacy, modules/[slug]), `components/` (ChatWidget, HudBottomGuard, Cityscape, AgentVideoCard, …), `lib/ttsText.ts` + `lib/ttsChunker.ts`, `i18n/`, `messages/{ru,en}.json`, `middleware.ts`, `next.config.js`.
- `nginx/nginx.conf` — только prod; `docker-compose.yml` (prod) и `docker-compose.dev.yml` (dev, volume mounts).
- Полное дерево с комментариями — `docs/architecture.md`.

## Сборка и запуск

Вся разработка идёт через dev-compose. Контейнеры: `feshchuk-dev-{postgres,redis,backend,celery,celery-beat,frontend}`. Порты: frontend `3000`, backend `8000`, postgres `5432`, redis `6379`.

```bash
cp .env.example .env   # заполнить POSTGRES_PASSWORD, DJANGO_SECRET_KEY, ROUTERAI_API_KEY, CONTEXT7_API_KEY

# Запуск / пересборка
docker compose -f docker-compose.dev.yml up -d --build

# Миграции
docker compose -f docker-compose.dev.yml exec backend python manage.py makemigrations
docker compose -f docker-compose.dev.yml exec backend python manage.py migrate

# Суперпользователь
docker compose -f docker-compose.dev.yml exec backend python manage.py createsuperuser

# Наполнение контентом (идемпотентно)
docker compose -f docker-compose.dev.yml exec backend python manage.py seed_portfolio
docker compose -f docker-compose.dev.yml exec backend python manage.py seed_modules
docker compose -f docker-compose.dev.yml exec backend python manage.py seed_legal_docs

# Логи
docker compose -f docker-compose.dev.yml logs -f backend celery frontend
```

Prod: `docker compose up -d --build` (backend сам делает `migrate` + `collectstatic`, gunicorn 4 workers; nginx отдаёт static/media и проксирует). После правок кода в prod — rebuild образа, в dev — достаточно restart (таблица `restart` vs `rebuild` — `docs/dev-workflow.md`).

## Быстрые проверки

После правок кода (полный набор команд, включая смоук API и чтение логов — `docs/dev-workflow.md`):

```bash
# Python/AI (pytest.ini в backend/ задаёт DJANGO_SETTINGS_MODULE)
docker compose -f docker-compose.dev.yml exec backend python -m pytest apps/ai_agent/tests/ -q

# TypeScript — ТОЛЬКО в контейнере frontend (на хосте EACCES)
docker compose -f docker-compose.dev.yml exec -T frontend npx tsc --noEmit
```

Правок кода нет — эти проверки не гонять. ESLint в репозитории не настроен.

## UI-инварианты

- Только тёмная киберпанк-тема; display-шрифт Geologica (self-hosted через next/font).
- HUD-геометрия: body `flex min-h-screen flex-col`, контент `flex-1`, футер `shrink-0`. Плеер (слева) и чат (справа) фиксированы к нижним углам через CSS-переменную `--hud-bottom`, которую выставляет `HudBottomGuard.tsx` (подключён в `layout.tsx` после ChatWidget) — над въезжающим футером панели поднимаются. Не ломать эту цепочку.
- `.cyber-frame` ломает `position: fixed` у потомков — не помещать fixed-элементы внутрь рамки.
- Никаких появляющихся/выезжающих анимаций у модалок и панелей (подтверждённое требование пользователя).
- Страницы App Router с useState/useEffect/motion — `'use client'`.
- ChatWidget подключён глобально в `app/[locale]/layout.tsx`; после правок чата проверять, что dev-сборка подхватила изменения (старая JS-сборка давала расхождение голоса и текста).

## Конвенции разработки

- **Кастомизация контента — через Django Admin**, не через правки Python-файлов/сидов. Подсказки пользователю формулировать в терминах Admin.
- **Комментарии** в коде — на русском, объясняют «почему» (скрытые ограничения, ловушки), а не «что». Стиль существующих комментариев в settings.py/next.config.js — ориентир.
- **Конфигурация — через env** (`.env`, читается через python-dotenv и compose `env_file`). Гибкие унифицированные решения предпочтительнее хардкода. `.env.example` — только плейсхолдеры.
- **Безопасность оценивать проактивно** до реализации: (rate limiting, CSRF/CORS, отсутствие ПДн-форм — ФЗ-152, IP-hash вместо сырых IP).
- **Git**: ветка `master`, коммиты в стиле `v0.0.XX` (инкремент версии). Remote — HTTPS, push работает через credential.helper store. `backend/celerybeat-schedule` и `backend/logs/django.log` — рантайм-артефакты, постоянно «грязные» в git status; не включать их в функциональные коммиты без необходимости. Не пушить без явной просьбы.
- **Отладочный мусор убирать** после завершения задачи (временные логи, print/console.log, тестовые данные).
- README — только актуальное состояние, простые таблицы «действие → результат», без сравнений со старым и без технических деталей.
- Пользователь (Константин) может коммитить и править файлы параллельно в других терминалах — перечитывать файлы перед правками, не затирать чужие изменения.
