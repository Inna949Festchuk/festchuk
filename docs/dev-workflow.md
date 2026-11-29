# Dev-воркфлоу, проверки и контент festchuk — справочник (on-demand)

Открывать ДО: пересборки/пересоздания контейнеров, правок `Dockerfile`/`requirements.txt`/`package.json`/`command` в compose/`.env`, прогона проверок (`pytest`, `tsc`, `manage.py`), отладки по логам, а также при работе с `seed_portfolio` и защитой кастомизации из Admin.

Перенесено из `QWEN.md` (разделы «Dev-воркфлоу: restart vs rebuild», «Проверка изменений», «Контент: seed_portfolio»). Тексты — дословные, номера ловушек — из исходного списка `QWEN.md`. Базовые команды запуска — по-прежнему в `QWEN.md`.

---

## Dev-воркфлоу: restart vs rebuild

В dev настроены volume mounts (`./backend:/app`, `./frontend:/app`), код синхронизируется автоматически:

| Изменение | Действие |
|-----------|----------|
| Python-код backend | Django runserver перезагрузится сам (StatReloader); Celery — `docker compose -f docker-compose.dev.yml restart celery` |
| Frontend TS/TSX/CSS | Next dev подхватит автоматически (HMR); при сомнениях — `restart frontend` |
| Dockerfile, requirements.txt, package.json, системные пакеты | `up -d --build <service>` |
| Новая `command`/env в compose | `up -d --force-recreate <service>` |
| Новый env-файл `.env` | `up -d --force-recreate` затронутых сервисов |

Осторожно: StatReloader прерывает in-flight запросы при правке Python-файлов — не редактировать backend во время долгих запросов (чат, seed).

## Проверка изменений

Первые автотесты в репозитории — PII-маскер (`backend/apps/ai_agent/tests/test_pii.py`, чистые функции, без БД и сети). Верификация:

```bash
# ПИИ-маскер и будущие тесты (pytest.ini в backend/ задаёт DJANGO_SETTINGS_MODULE)
docker compose -f docker-compose.dev.yml exec backend python -m pytest apps/ai_agent/tests/ -q

# TypeScript — ТОЛЬКО внутри контейнера (на хосте EACCES/зависание из-за root-owned tsconfig.tsbuildinfo)
docker compose -f docker-compose.dev.yml exec -T frontend npx tsc --noEmit

# ESLint в репозитории не настроен (next lint спрашивает конфиг интерактивно) — основной чек tsc

# Django-проверки и проверка несозданных миграций
docker compose -f docker-compose.dev.yml exec backend python manage.py check
docker compose -f docker-compose.dev.yml exec backend python manage.py makemigrations --check --dry-run

# Смоук API
curl -s http://localhost:8000/api/health/
curl -s http://localhost:8000/api/projects/
```

Плюс ручная проверка в браузере (http://localhost:3000) и чтение последних строк логов (`tail -n 50 backend/logs/django.log`, `docker compose -f docker-compose.dev.yml logs --tail=50`). EACCES на `tsconfig.tsbuildinfo` при хостовом tsc — не ошибка типов, а права; гнать tsc в контейнер.

## Контент: seed_portfolio

Идемпотентная команда: перечисляет публичные не-форк репозитории GitHub (`Inna949Festchuk`), парсит статьи автора Хабра (`dilmah949`), скачивает README/контент/обложки, генерирует RAG-эмбеддинги. Флаги: `--force-images`, `--no-images`, `--no-readme`, `--no-embed`, `--flush` (удалить ВСЁ перед заполнением — осторожно).

Защита кастомизации: записи, отредактированные в Admin, seed не затирает; флаг «Синхронизировать» в Admin управляет обновлением из источника. «Избранное» (featured) — ровно 6 проектов на главной в bento-сетке (1 large + 5 small). Обложки статей должны совпадать с превью на странице автора Хабра; whitelist скачивания картинок не включает habr.com — учитывать при правках.


## Ловушки (номера — из исходного списка QWEN.md)

**Ловушка 1.** tsc на хосте → EACCES/зависание; только `docker compose exec -T frontend npx tsc --noEmit`.

