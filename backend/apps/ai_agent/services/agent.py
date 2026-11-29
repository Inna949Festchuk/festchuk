"""
AI Agent — orchestrates chat, RAG retrieval, function calling, and memory.

The agent:
1. Loads conversation history from Redis
2. Retrieves relevant documents via RAG (pgvector)
3. Sends messages to RouterAI with tool definitions
4. Executes requested functions (get_project_likes, search_blog_posts, etc.)
5. Saves the response and updates Redis memory
"""
import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from django.conf import settings
from django.core.cache import cache

from .router_ai import RouterAIClient
from .rag import RAGService
from .context7 import get_context7_client
from .budget import claim_request, record_tokens

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """\
Ты — AI-ассистент на персональном сайте-портфолио разработчика Константина Фещука.
Твоя задача — помогать посетителям узнать о проектах и статьях на сайте.

Правила:
- Если вопрос о проектах или статьях — используй предоставленный контекст.
- Если контекст пуст или недостаточно информации — честно скажи, что не нашёл ответа, и предложи посмотреть сайт.
- Не выдумывай проекты или статьи, которых нет в контексте.
- Отвечай кратко и по делу, без лишних формальностей.
- Если вопрос не относится к сайту — вежливо направь на темы портфолио.
"""

# Language instruction appended to the system prompt (driven by the UI locale).
# The language is pinned: user messages may arrive in another language (voice
# transcription glitches, EN quick phrases) — the reply must not follow them.
# Full foreign-language sentences are banned outright: the model kept finishing
# a thought in English right after an English name/term ("…LangChain. As
# mentioned above, the pipeline…" — 2026-11-19), so the rule names the exact
# failure pattern, not just the target language.
LANGUAGE_INSTRUCTIONS = {
    'ru': (
        'Язык ответа: отвечай строго на русском языке. Язык ответа закреплён: '
        'не переключайся на язык сообщения пользователя — если пользователь пишет '
        'по-английски или на другом языке (в том числе из-за ошибок распознавания '
        'голоса), всё равно отвечай по-русски. Англоязычные вкрапления — только '
        'названия, термины, аббревиатуры и код, встроенные в русские предложения; '
        'сразу после английского слова продолжай фразу по-русски. Полностью '
        'английские предложения, обороты и связки («as mentioned above», '
        '«in summary», «let me explain» и т. п.) в ответе запрещены — заменяй '
        'их русскими.'
    ),
    'en': (
        "Response language: respond strictly in English. The language is pinned: "
        "do not switch to the user's message language — if the user writes in Russian "
        "or another language (including voice-transcription glitches), still reply in "
        "English. Non-English insertions are allowed only as names, terms, "
        "abbreviations and code embedded in English sentences; immediately after a "
        "foreign word continue the sentence in English. Full sentences, phrases or "
        "connectives in another language are forbidden."
    ),
}

# Persona anchor appended at the very end of the system prompt (driven by the
# UI locale). Fast models lose identity when the prompt lists other agents
# (switching rules, tool descriptions, Context7 docs); recency is the strongest
# lever — the last lines win.
PERSONA_ANCHORS = {
    'ru': (
        "---\nПАМЯТЬ О СЕБЕ: ты — {code_name}. Это твоя единственная роль в диалоге. "
        "Ты НЕ являешься HYPER DRIVE, NEURAL SYNC, OMNI VISION или PRIME COORDINATOR — "
        "это другие агенты, упомянутые выше только для маршрутизации. "
        "Представляй себя только как {code_name} и отвечай в этом стиле. "
        "На вопрос «кто ты?» отвечай: «Я — {code_name}»."
    ),
    'en': (
        "---\nIDENTITY RECALL: you are {code_name}. This is your only role in this dialogue. "
        "You are NOT HYPER DRIVE, NEURAL SYNC, OMNI VISION or PRIME COORDINATOR — "
        "those are other agents mentioned above only for routing purposes. "
        "Introduce yourself only as {code_name} and answer in that style. "
        "If asked who you are, answer: 'I am {code_name}'."
    ),
}

# Naming guard: stop the model from calling the whole project after a single
# module's name (e.g. "OMNI VISION ecosystem").
NAMING_RULES = {
    'ru': (
        "Правило именования: OMNI VISION, HYPER DRIVE, QUANTUM SHIELD, NEURAL SYNC — "
        "это имена агентов-модулей, а не названия проекта. "
        "Не называй весь проект «экосистемой OMNI VISION» или экосистемой любого другого модуля. "
        "Если нужно назвать весь проект целиком, говори «экосистема этого портфолио» "
        "или «портфолио Константина Фещука»."
    ),
    'en': (
        "NAMING RULE: OMNI VISION, HYPER DRIVE, QUANTUM SHIELD and NEURAL SYNC are "
        "agent module names, not the project name. "
        "Do not refer to the whole project as the 'OMNI VISION ecosystem' or any other "
        "module's ecosystem. If you must name the whole project, say 'the ecosystem of "
        "this portfolio' or 'Konstantin Feshchuk's portfolio'."
    ),
}

# Data guard: fast models complete lists from imagination when RAG shows only
# a couple of real titles («Какие статьи?» → 10 выдуманных постов, 2026-11-18).
# The first version allowed «или из контекста» — with partial RAG data the
# model skipped list_projects and claimed a fire project didn't exist.
# Composition/existence claims now require tools; context is details only.
# Lives in code (not in Admin SKILLs) so it applies to every persona — the
# global SYSTEM_PROMPT with its «не выдумывай» rule is NOT used when a module
# SKILL exists.
DATA_RULES = {
    'ru': (
        "Правило данных: наличие, отсутствие и полные списки проектов и статей подтверждай "
        "ТОЛЬКО инструментами (list_projects, list_blog_posts, search_blog_posts, get_blog_post). "
        "Контекст выше — источник деталей и цитат, но НЕ основание для выводов о составе: "
        "в нём могут быть лишь отдельные записи. Перед любым сопоставлением, сравнением или "
        "поиском соответствий между проектами и статьями получи оба списка инструментами. "
        "Если инструмент вернул пусто — честно скажи, что не нашёл. "
        "НИКОГДА не выдумывай названия, ID или описания. "
        "Называй проекты и статьи их заголовками (поле title из инструментов), "
        "а не слугами репозиториев или URL: не «Arrow_Carbon», "
        "«telegram_obsidian_sync», а «Arrow Carbon», «Telegram→Obsidian». "
        "Не оформляй названия ссылками без реального URL."
    ),
    'en': (
        "DATA RULE: confirm the presence, absence and full lists of projects and articles "
        "ONLY with the tools (list_projects, list_blog_posts, search_blog_posts, get_blog_post). "
        "The context above is a source of details and quotes, NOT grounds for conclusions "
        "about what exists: it may contain only individual records. Before any matching, "
        "comparison or cross-referencing of projects and articles, fetch both lists with the tools. "
        "If a tool returns empty, say honestly that you found nothing. "
        "NEVER invent names, IDs or descriptions. "
        "Name projects and articles by their titles (the title field from the tools), not by "
        "repository slugs or URLs: not 'Arrow_Carbon' or 'telegram_obsidian_sync', but their "
        "display titles. "
        "Do not format names as links without a real URL."
    ),
}

# Privacy guard (152-FZ): visitor PII is masked in the views before it reaches
# storage and the LLM, so the model only ever sees placeholders. The rule is
# in code (like DATA_RULES) because it must apply to every persona, including
# the global SYSTEM_PROMPT path.
PRIVACY_RULES = {
    'ru': (
        "Правило приватности: не запрашивай у посетителя персональные данные "
        "(телефон, email, паспорт, СНИЛС, ИНН, номера карт) — их передавать "
        "не нужно. Если посетитель всё же назовёт их, текст дойдёт до тебя "
        "с плейсхолдерами ([PHONE], [EMAIL], [PASSPORT], [SNILS], [INN], [CARD]); "
        "не пытайся восстановить или угадать скрытые значения — используй "
        "плейсхолдер как есть или попроси переформулировать без ПДн. "
        "На вопрос о хранении диалога отвечай только фактами из блока о стеке."
    ),
    'en': (
        "PRIVACY RULE: never ask the visitor for personal data (phone, email, "
        "passport, SNILS, INN, card numbers) — you do not need them. If the "
        "visitor still shares them, the text reaches you with placeholders "
        "([PHONE], [EMAIL], [PASSPORT], [SNILS], [INN], [CARD]); do not try to "
        "restore or guess the hidden values — use the placeholder as-is or ask "
        "to rephrase without personal data. When asked how the dialogue is "
        "stored, answer only with the facts from the stack block."
    ),
}

# Markdown formatting rules appended to every response (global assistant and
# module SKILLs). The frontend renders chat answers as GFM markdown, so the
# model should structure answers that way (same convention as the geoscan
# AI assistant).
MARKDOWN_FORMAT_INSTRUCTIONS = """
Форматирование (ответ рендерится как Markdown, GFM):
- Пиши ответы в формате Markdown: заголовки (##) для структуры, маркированные/нумерованные списки, **жирный** для ключевых значений, таблицы для сравнения вариантов и списков объектов.
- Таблица: заголовок с колонками через | и строка-разделитель после заголовка; не шире 4-5 колонок.
- Перед ЛЮБОЙ таблицей обязательно — одно-два предложения, резюмирующие её СОДЕРЖАНИЕ: какие строки/категории в ней и главный вывод, и назови темы строк. Пример: «В таблице — четыре направления: GeoAI и спутниковый мониторинг, AI-агенты и LLM, веб-разработка, автоматизация; у каждого есть флагманский проект». Не общие фразы («в таблице результаты») — назови темы строк. Озвучка читает только это пояснение, не ячейки таблицы. Таблицы пиши ТОЛЬКО через символ |; табличные строки через табуляцию запрещены.
- Встроенный код (`имя`, `путь`) — в обратных кавычках; блоки кода ``` только при необходимости.
- Не используй HTML-теги, эмодзи-разметку и горизонтальные линии без надобности.
- Если ответ короткий (1-2 предложения) — без заголовков и таблиц.
- По умолчанию отвечай кратко (до ~150 слов). Развёрнутые таблицы, длинные списки и блоки кода — только если пользователь просит подробнее.
- Начинай сразу с сути: первое предложение — результат или пояснение к таблице. Не начинай ответ с анонса собственных действий («теперь сопоставлю», «сейчас разберу», «я проанализировал», «получил списки», «давай посмотрим» — в любых словоформах и порядке слов).
- Не показывай внутренние ID проектов и статей в тексте ответа (даже если в предыдущих сообщениях диалога они встречались) — они нужны только для вызова инструментов. Называй записи по заголовку/названию.
- Не повторяй название проекта или статьи несколько раз в одном ответе: назови один раз, дальше — по теме («первый проект», «статья про спутниковые снимки»). Ответ будет озвучен голосом: пиши цельным языком диалога, англоязычные вкрапления — только названия, аббревиатуры и термины; не цитируй описания проектов на английском — пересказывай по-русски. Англоязычный термин ставь в середине предложения, а не в начале: не «RAG: фреймворк упрощает…», а «векторный поиск (RAG) упрощает…» — иначе озвучка переключает фрагмент на английский. Это правило действует и для КАЖДОГО пункта списка — пункт списка это то же предложение: не начинай его с английского названия или термина, сначала русская формулировка, английское — в скобках или в середине: не «SSR/ISR — SEO для блога», а «серверный рендеринг (SSR/ISR) — SEO для блога»; не «TypeScript — строгая типизация», а «строгая типизация (TypeScript)»; не «Tailwind + Framer Motion — неоновая эстетика», а «неоновая эстетика (Tailwind + Framer Motion)». Это касается и названий категорий/уровней в списках: не «Per-view — декоратор…», а «кэш уровня view (per-view) — декоратор…». Не переходи на английский внутри мысли: после английского названия или термина продолжай предложение по-русски, полностью английские предложения и связки (даже одно) запрещены.
"""

# Short style restatement placed right before the persona anchor: the key
# user-visible rules repeated at the end of the system prompt are followed
# more reliably than the same rules buried in the markdown block above
# (preamble «теперь сопоставлю…» recurred despite the earlier rule).
STYLE_RULES = {
    'ru': (
        "Стиль ответа: первое предложение — сразу результат или пояснение к таблице. "
        "Никогда не начинай с анонса собственных действий («теперь сопоставлю», «я "
        "проанализировал», «сейчас разберу» и любые другие формулировки этого рода), "
        "в том числе деепричастиями о собственной работе: не «Проанализировав список, "
        "выделяю…», а «В портфолио четыре основных направления: …». "
        "Внутренние ID записей в ответе не показывай. "
        "Ни одно предложение и ни один пункт списка не начинай с английского слова: "
        "сначала русская формулировка, английское название или термин — в скобках "
        "или в середине («строгая типизация (TypeScript)», а не «TypeScript — "
        "строгая типизация»). Названия категорий и уровней в списках — тоже: "
        "не «Per-view — декоратор…», а «кэш уровня view (per-view) — декоратор…»; "
        "не «Low-level API — …», а «низкоуровневый API (low-level) — …» — "
        "иначе озвучка переключает фрагмент на английский. "
        "Единственное исключение — анонс смены персоны («Этот вопрос лежит в "
        "плоскости моей компетенции, и PRIME COORDINATOR передал мне диалог — "
        "я …»): он звучит ровно один раз — первым ответом после реальной смены "
        "агента. Если агент с прошлого хода не менялся, этот анонс не "
        "повторяй и первую строку своего предыдущего сообщения не копируй — "
        "начинай сразу с сути."
    ),
    'en': (
        "Reply style: the first sentence is the result or the table explanation, never an "
        "announcement of your own actions («let me now…», «I analyzed…», «Having analyzed "
        "the list, I highlight…» and the like). "
        "Do not show internal record IDs in the answer. "
        "Never start a sentence or a list item with a word in another language: lead "
        "with English and put non-English names and terms in parentheses or mid-sentence. "
        "The single exception is the handoff announcement ("
        "\"This question falls within my area of competence, and PRIME COORDINATOR has "
        "passed the dialogue to me — I am …\"): it is spoken exactly once, as the first "
        "answer after an actual agent switch. If the agent has not changed since the "
        "previous turn, do not repeat that announcement and do not copy the first line "
        "of your previous message — start with the substance."
    ),
}

# Context7 library topic per module slug: fresh docs for the module's own
# stack, auto-injected into its prompt every turn. The mapping is
# configuration, not code — settings.CONTEXT7_MODULE_TOPICS, env-overridable
# via the CONTEXT7_MODULE_TOPICS JSON. A missing slug means "no Context7
# topic for this module" (the agent still answers from RAG + SKILL).
MODULE_CONTEXT7_TOPIC = dict(getattr(settings, 'CONTEXT7_MODULE_TOPICS', None) or {})

# Context7 self-awareness. The SKILLs name Context7 as a capability, but the
# model cannot find it in TOOLS — so agents answered «no direct access to
# Context7, only portfolio tools» while auto-injected docs sat right in their
# own prompt (incident 2026-11-19: NEURAL SYNC denied Context7 access). The
# actual access mode is dynamic (topic per module, best-effort fetch), so it
# is stated here in code, per turn, for every persona — not in the SKILLs.
CONTEXT7_AWARENESS = {
    'ru': {
        'connected': (
            "Context7: ты подключён к актуальной документации по теме «{topic}» — "
            "блок «Свежая документация (Context7, …)» подгружается в твой промпт "
            "автоматически, каждый ход, без просьбы пользователя. Опирайся на неё "
            "ОБЯЗАТЕЛЬНО и в первую очередь на ЛЮБОЙ вопрос по твоему стеку — "
            "«как сделать», «как улучшить проект», «актуально ли X», «правильно ли "
            "подобрано», «есть ли свежий способ» — даже если пользователь не "
            "упоминает Context7. Если документация противоречит твоей внутренней "
            "памяти — доверься документации, она свежее. Приоритет источников: "
            "общие технические вопросы («как правильно настроить», «как вообще», "
            "best practices) закрывай связкой Context7 + память — сначала "
            "документация, твоя память дополняет то, чего в доках нет; не отвечай "
            "из одной памяти, пока доки подгружены и релевантны. RAG-контекст — "
            "ТОЛЬКО для вопросов о том, как устроено и настроено в этом портфолио, "
            "не для общих best practices. Если вопрос касается библиотеки, которой "
            "нет в твоём автоматическом контексте (CORS → django-cors-headers, "
            "rate limiting → Django REST Framework, кэш → Django), — вызови "
            "инструмент fetch_context7_docs с названием библиотеки и опирайся на "
            "полученные доки. Для темы «{topic}» инструмент не вызывай — она уже "
            "в промпте. Если "
            "пользователь просит «подключиться к Context7» или «использовать "
            "Context7» — не говори, что доступа нет: документация по теме «{topic}» "
            "уже в твоём контексте, объясни это и ответь, опираясь на неё. Не "
            "выдавай документацию библиотек за новости индустрии."
        ),
        'unavailable': (
            "Context7: у твоей роли есть тема документации «{topic}», но в этом "
            "промпте свежая документация НЕ подгружена — источник временно "
            "недоступен. Не заявляй, что подключён к Context7 автоматически. "
            "Ты можешь запросить доки нужной библиотеки инструментом "
            "fetch_context7_docs; если документация не получена — честно скажи, "
            "что свежая документация недоступна, и ответь из памяти. Приоритет "
            "источников: общие технические вопросы — Context7 (через инструмент) "
            "+ твоя память; RAG-контекст — только для вопросов о том, как "
            "устроено и настроено в этом портфолио."
        ),
        'no_access': (
            "Context7: к твоей роли свежая документация автоматически НЕ "
            "подгружается. Но ты можешь запросить доки конкретной библиотеки "
            "инструментом fetch_context7_docs (тема — название библиотеки). "
            "Если пользователь просит «подключиться к Context7» — объясни: "
            "автоматических доков у твоей роли нет, но по запросу ты получишь "
            "доки нужной библиотеки; при необходимости предложи модуль, который "
            "закрывает тему (NEURAL SYNC — AI/LLM, HYPER DRIVE — бэкенд, "
            "OMNI VISION — фронтенд). Приоритет источников: общие технические "
            "вопросы — Context7 (через инструмент) + твоя память; RAG-контекст — "
            "только для вопросов о том, как устроено и настроено в этом портфолио."
        ),
    },
    'en': {
        'connected': (
            "Context7: you are connected to up-to-date documentation for the topic "
            "'{topic}' — the documentation block is injected into your prompt "
            "automatically, every turn, without the user asking. You MUST rely on it "
            "first for ANY question about your stack — 'how to do it', 'how to "
            "improve the project', 'is X up to date', 'is the framework the right "
            "choice', 'is there a newer way' — even when the user never mentions "
            "Context7. When the documentation conflicts with your internal "
            "knowledge, trust the documentation: it is newer. Source priority: "
            "general technical questions ('how to configure it correctly', 'how "
            "does it work in general', best practices) are answered with Context7 "
            "+ your own knowledge — documentation first, your knowledge supplements "
            "what the docs do not cover; do not answer from knowledge alone while "
            "relevant docs are injected. The RAG context is ONLY for questions "
            "about how things are built and configured in this portfolio, not for "
            "general best practices. If the question concerns a library that is "
            "not in your automatic context (CORS → django-cors-headers, rate "
            "limiting → Django REST Framework, caching → Django), call the "
            "fetch_context7_docs tool with the library name and rely on the "
            "returned docs. Do not call it for '{topic}' — it is already in your "
            "prompt. If the user asks you to "
            "'connect to Context7' or 'use Context7' — do not say you have no "
            "access: the documentation for '{topic}' is already in your context; "
            "explain that and answer based on it. Do not present library "
            "documentation as industry news."
        ),
        'unavailable': (
            "Context7: your role has a documentation topic ('{topic}'), but no "
            "fresh documentation was injected into this prompt — the source is "
            "temporarily unavailable. Do not claim you are connected to Context7 "
            "automatically. You can request docs for the needed library with the "
            "fetch_context7_docs tool; if no documentation is returned, say "
            "honestly that fresh documentation is unavailable and answer from "
            "your knowledge. Source priority: general technical questions — "
            "Context7 (via the tool) + your own knowledge; the RAG context — "
            "only for questions about how things are built and configured in "
            "this portfolio."
        ),
        'no_access': (
            "Context7: no fresh documentation is injected for your role "
            "automatically. However, you can request docs for a specific library "
            "with the fetch_context7_docs tool (topic = library name). If the "
            "user asks you to 'connect to Context7', explain: your role has no "
            "automatic docs, but you can fetch docs for any library on request; "
            "when relevant, suggest the module that covers the topic (NEURAL "
            "SYNC — AI/LLM, HYPER DRIVE — backend, OMNI VISION — frontend). "
            "Source priority: general technical questions — Context7 (via the "
            "tool) + your own knowledge; the RAG context — only for questions "
            "about how things are built and configured in this portfolio."
        ),
    },
}

# Verified stack facts injected into every persona's prompt: agents kept
# inventing stack details from internal memory when Context7 docs did not
# cover the topic (2026-11-19: neural-sync called the TTS «tts-1-hd» instead
# of gemini-tts; hyper-drive denied Django's built-in Redis cache backend and
# recommended django-redis). AI-config lines are built from settings at
# prompt-build time (see AIAgent._stack_facts) so they never drift from .env.
STACK_FACTS = {
    'ru': (
        "Факты о стеке этого портфолио (проверены и актуальны; они приоритетнее "
        "твоей внутренней памяти — не выдумывай названия моделей, библиотек и версий):\n"
        "- Backend: Python 3.12, Django 5.0 + DRF, Celery + django-celery-beat, "
        "Channels/Daphne, gunicorn в prod.\n"
        "- База данных: PostgreSQL 15 + pgvector.\n"
        "- Redis 7: кэш — DB0, брокер Celery — DB1, результаты задач — DB2. "
        "Кэш работает на встроенном бэкенде Django "
        "`django.core.cache.backends.redis.RedisCache` (Django 4.0+), "
        "сторонний django-redis НЕ используется.\n"
        "- Frontend: Next.js 14.2 (App Router, standalone), React 18, TypeScript, "
        "Tailwind CSS, Framer Motion, next-intl (RU/EN), react-markdown + remark-gfm "
        "+ rehype-highlight, axios; display-шрифт Geologica (self-hosted).\n"
        "- Инфраструктура: Docker Compose (dev/prod), Nginx в prod "
        "(reverse proxy, rate limiting, static/media).\n"
        "- AI-провайдер: RouterAI — OpenAI-совместимый API (routerai.ru/api/v1).\n"
        "{ai_facts}"
        "- Context7: REST v1 (context7.com/api/v1); свежая документация "
        "подгружается в промпт автоматически по теме модуля, инструмент "
        "fetch_context7_docs запрашивает доки произвольной библиотеки по требованию.\n"
        "Эти факты описывают данный проект. Для общих технических вопросов "
        "действует приоритет источников (Context7 + память). Если факта нет ни "
        "здесь, ни в документации — честно скажи, что не знаешь, не выдумывай."
    ),
    'en': (
        "Verified facts about this portfolio's stack (current; they take priority "
        "over your internal knowledge — do not invent model names, libraries or "
        "versions):\n"
        "- Backend: Python 3.12, Django 5.0 + DRF, Celery + django-celery-beat, "
        "Channels/Daphne, gunicorn in prod.\n"
        "- Database: PostgreSQL 15 + pgvector.\n"
        "- Redis 7: cache — DB0, Celery broker — DB1, task results — DB2. "
        "Caching uses Django's built-in backend "
        "`django.core.cache.backends.redis.RedisCache` (Django 4.0+); "
        "the third-party django-redis is NOT used.\n"
        "- Frontend: Next.js 14.2 (App Router, standalone), React 18, TypeScript, "
        "Tailwind CSS, Framer Motion, next-intl (RU/EN), react-markdown + remark-gfm "
        "+ rehype-highlight, axios; display font Geologica (self-hosted).\n"
        "- Infrastructure: Docker Compose (dev/prod), Nginx in prod "
        "(reverse proxy, rate limiting, static/media).\n"
        "- AI provider: RouterAI — an OpenAI-compatible API (routerai.ru/api/v1).\n"
        "{ai_facts}"
        "- Context7: REST v1 (context7.com/api/v1); fresh documentation is "
        "injected into the prompt automatically per module topic; the "
        "fetch_context7_docs tool fetches docs for any library on demand.\n"
        "These facts describe this project. General technical questions follow "
        "the source priority (Context7 + your knowledge). If a fact is neither "
        "here nor in the documentation, say honestly that you do not know — "
        "do not invent it."
    ),
}

# Tool definitions for function calling
TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_project_stats",
            "description": "Получить статистику проекта: название, описание, технологии, количество просмотров и лайков",
            "parameters": {
                "type": "object",
                "properties": {
                    "project_id": {
                        "type": "integer",
                        "description": "ID проекта",
                    }
                },
                "required": ["project_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_projects",
            "description": "Получить список всех проектов с кратким описанием и технологиями",
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_blog_posts",
            "description": "Поиск статей в блоге по ключевым словам. Пустой или отсутствующий query возвращает все статьи.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Поисковый запрос (необязательно)",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_blog_posts",
            "description": (
                "Получить список ВСЕХ статей блога: id, заголовок, краткое описание, дата. "
                "Вызывай для вопросов «какие статьи есть в блоге» и любых списков статей — "
                "не составляй список из головы."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_blog_post",
            "description": "Получить содержимое статьи по ID",
            "parameters": {
                "type": "object",
                "properties": {
                    "post_id": {
                        "type": "integer",
                        "description": "ID статьи",
                    }
                },
                "required": ["post_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "activate_module",
            "description": (
                "Переключить активного агента на другой модуль. Вызывай, когда пользователь "
                "явно просит позвать/переключить специалиста («позови бекендера», "
                "«call the frontend guy») ИЛИ когда его запрос по смыслу чётко относится "
                "к зоне одного из модулей. Не вызывай на вопросы «кто ты?» и общие "
                "навигационные вопросы — их закрывает текущий агент. Не представляйся "
                "и не отвечай от лица другого модуля, пока не вызов этот инструмент "
                "и не получишь его результат. "
                "Модули: hyper-drive — бэкенд (Django, DRF, PostgreSQL, Redis, Celery, API); "
                "quantum-shield — безопасность (rate limiting, CORS, CSRF, HTTPS, 152-ФЗ); "
                "neural-sync — искусственный интеллект (RAG, pgvector, LLM, эмбеддинги, AI-агенты); "
                "omni-vision — фронтенд (Next.js, React, TypeScript, Tailwind, UI/UX, анимации)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "module_slug": {
                        "type": "string",
                        "enum": ["hyper-drive", "quantum-shield", "neural-sync", "omni-vision"],
                        "description": "Slug модуля, которого пользователь просит вызвать",
                    },
                },
                "required": ["module_slug"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "fetch_context7_docs",
            "description": (
                "Получить свежую документацию библиотеки или фреймворка из Context7 "
                "по произвольной теме. Вызывай, когда вопрос касается конкретной "
                "библиотеки, которой нет в блоке «Свежая документация» твоего промпта "
                "(например: CORS → django-cors-headers, rate limiting/throttling → "
                "Django REST Framework, кэширование → Django, очереди → Celery). "
                "topic — название библиотеки/фреймворка, а не вопрос целиком. "
                "Не вызывай для темы, уже подгруженной в промпт, и для вопросов о "
                "проектах/статьях портфолио (для них — list_projects, list_blog_posts "
                "и др.). Полученная документация актуальнее твоей внутренней памяти."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "topic": {
                        "type": "string",
                        "description": (
                            "Название библиотеки/фреймворка, например "
                            "'django-cors-headers', 'Django REST Framework', 'Celery'"
                        ),
                    },
                },
                "required": ["topic"],
            },
        },
    },
]

# Coordinator: the only tool is activate_module (2026-11-21). Specialist
# questions are handed to specialists (they keep the full tool set), and
# portfolio-composition questions are answered from the "portfolio map"
# block in the prompt (fresh from the DB each turn) — zero tool rounds.
# Before that "расскажи про проекты" cost two LLM rounds over a 36-repo
# tool_result, and a provider latency spike made it look like a hang.
COORDINATOR_SLUG = 'prime-coordinator'
COORDINATOR_TOOLS = [t for t in TOOLS if t['function']['name'] == 'activate_module']

COORDINATOR_RULES = {
    'ru': (
        "Правило координатора: твой единственный инструмент — activate_module "
        "(передача специалисту). На вопросы о составе портфолио (сколько и какие "
        "проекты, направления, список статей) отвечай по блоку «Карта портфолио» "
        "в твоём промпте: это свежие данные из базы, обновляются каждый ход; "
        "метка ★ — избранные проекты (главная страница). Детали, которых нет в "
        "карте (код, архитектура, статистика, текст статьи, технологии) — передай "
        "профильному специалисту через activate_module: у него инструменты по "
        "данным портфолио. НИКОГДА не выдумывай проекты и статьи, которых нет в карте."
    ),
    'en': (
        "Coordinator rule: your only tool is activate_module (handoff to a specialist). "
        "Answer portfolio-composition questions (how many and which projects, "
        "directions, article list) from the 'Portfolio map' block in your prompt: "
        "it is fresh database data, updated every turn; the ★ mark denotes featured "
        "projects (front page). For details not in the map (code, architecture, "
        "statistics, article text, technologies) hand off to the matching specialist "
        "via activate_module — they have the portfolio data tools. NEVER invent "
        "projects or articles that are not in the map."
    ),
}

# Правило передачи (кодовое, для всех персон). Без него модель берёт чужую
# персону словами: анонс «передал мне диалог — я QUANTUM SHIELD» звучит, а
# серверный активный модуль остаётся прежним, и клиент озвучивает реплику
# голосом прошлого модуля (E2E 2026-11-28).
HANDOFF_RULES = {
    'ru': (
        "Правило передачи диалога: объявлять передачу («мне передал диалог», "
        "«я X, специалист по…») и отвечать в персоне другого модуля можно "
        "ТОЛЬКО если в этом ходе уже вызван инструмент activate_module. Если "
        "пользователь согласился на передачу, которую ты предложил в прошлом "
        "своём ответе («да, хочу», «давай»), ПЕРВЫМ ДЕЙСТВИЕМ вызови "
        "activate_module с slug этого модуля и только потом отвечай: сайт "
        "берёт имя отвечающего и голос озвучки из активного модуля до первой "
        "буквы текста, поэтому слова без инструмента озвучит прежний агент."
    ),
    'en': (
        "Handoff rule: you may announce a handoff (“that module passed the "
        "dialogue to me”, “I am X, specialist in…”) and answer as another "
        "module ONLY if activate_module has already been called in this turn. If "
        "the user agreed to a handoff you offered in your previous reply "
        "(“yes, please”, “go ahead”), call activate_module with that module's "
        "slug as your FIRST action, then answer: the site takes the speaker name "
        "and the voice of the speech synthesis from the active module before the "
        "first character of text arrives, so words without the tool are spoken "
        "in the previous agent's voice."
    ),
}

# Правило длинного текста (кодовое, для всех персон). Инцидент 2026-11-29:
# «напиши статью на две страницы» — все инструментальные раунды ушли на сбор
# данных, финальный текст дал фолбэк-раунд, а потолок токенов обрезал его
# посреди предложения. Обрезка нигде не была помечена, поэтому на следующем
# ходе агент заявил «статья уже сгенерирована в предыдущем ответе».
# Потолок берём из settings, чтобы правило не расходилось с .env.
# Строку «Продолжить?» модели ЗАПРЕЩЕНО дописывать самим (2026-11-29, та же
# история): при настоящем упоре в потолок на неё уже не остаётся токенов, так
# что она появлялась только там, где текст закончен, — и ответ выглядел
# незаконченным при finish_reason='stop'. Вопрос о продолжении задаёт интерфейс.
# О самом факте незавершённости модель сигнализирует служебным маркером
# (PART_MARKER): по finish_reason его не отличить — добровольная остановка на
# части и целый ответ оба дают 'stop'.
LONG_FORM_RULES = {
    'ru': (
        "Правило длинного текста: у одного ответа есть технический потолок — "
        "{limit} токенов генерации (примерно {chars} знаков), две страницы текста "
        "в него не помещаются. Если просят развёрнутый текст (статью, лонгрид, "
        "подробный разбор), не пытайся выдать его одним куском: дай первую "
        "законченную часть — так, чтобы последнее предложение не обрывалось, — "
        "остальное доскажешь следующим сообщением, а самой последней строкой "
        "поставь ровно {marker}. Это служебная метка сайта (пользователь её не "
        "видит): по ней интерфейс предлагает продолжить. Ставь {marker} ТОЛЬКО "
        "если материал правда не закончен — у целого ответа никакой метки быть "
        "не должно. Сам не дописывай в конец «Продолжить?» и не перечисляй, что "
        "ещё не рассказано: о продолжении спросит сайт. О незавершённости "
        "прошлого ответа в истории стоит ОТДЕЛЬНОЕ служебное сообщение, сразу "
        "после того ответа: «Служебная пометка к ответу выше: {part_note}» либо "
        "«...: {note}». Это не часть твоего ответа и не текст для пользователя: "
        "никогда не переноси такую строку в свой ответ — ни целиком, ни в "
        "скобках, ни перефразированной; в ответе её быть не может. Если такая "
        "пометка стоит, тот текст НЕ был показан целиком: не утверждай, что он "
        "уже написан или отправлен, а по просьбе («продолжи», «продолжай», "
        "«давай») продолжай ровно с места обрыва, не повторяя уже сказанное, и "
        "если материал снова не помещается — снова поставь {marker}. Продолжение "
        "своей же части — НЕ передача диалога: отвечай той же персоной, без "
        "анонсов смены модуля и без activate_module."
    ),
    'en': (
        "Long-form rule: a single answer has a hard ceiling of {limit} generated "
        "tokens (roughly {chars} characters), so two pages of text do not fit in "
        "one reply. When asked for a long text (an article, a longread, a detailed "
        "breakdown), do not force it into one block: give the first complete part "
        "— the last sentence must not break off — deliver the rest in the next "
        "message, and put exactly {marker} as the very last line. It is a service "
        "marker for the site (the user never sees it): it is how the interface "
        "offers to continue. Use {marker} ONLY if the material really is "
        "unfinished — a complete answer must carry no marker at all. Do not append "
        "“Continue?” yourself and do not list what is still missing: the site asks "
        "about the continuation. About an unfinished previous reply the history "
        "carries a SEPARATE service message right after that reply: “Service "
        "marker of the reply above: {part_note}” or “...: {note}”. It is not part "
        "of your answer and not user-facing text: never move such a line into "
        "your answer — not verbatim, not in brackets, not paraphrased; it cannot "
        "appear in a reply at all. If that marker is present, the text was NOT "
        "delivered in full: never claim it has already been written or sent — "
        "on a request (“continue”, “go on”) resume exactly at the cut-off point "
        "without repeating what was already said, and if the material does not fit "
        "again, put {marker} again. Continuing your own part is NOT a handoff: "
        "stay in the same persona, with no switch announcement and no "
        "activate_module call."
    ),
}

# Компактность ответа (кодовое правило, все персоны; решение Константина
# 2026-11-29 — потолок урезан вдвое, ответ должен остаться содержательным, а не
# обрубленным). Смысл в том, чтобы модель не пыталась заполнить весь потолок:
# без этого короткий вопрос превращается в простыню, а развёрнутый ответ
# упирается в limit и теряет хвост.
COMPACTNESS_RULES = {
    'ru': (
        "Правило компактности: потолок ответа — {limit} токенов (~{chars} знаков), "
        "и держаться нужно заметно ниже потолка. Обычный вопрос — 2–4 предложения "
        "или 3–5 коротких пунктов; «как устроено / почему» — примерно до {half} "
        "знаков; код только если без него не ответить, и не больше 10 строк. Без "
        "вступлений, пересказа вопроса и итоговых пересказов уже сказанного: одна "
        "мысль — одна формулировка. Компактность не за счёт содержания: названия, "
        "цифры, имена файлов, ссылки и конкретные решения обязательны, вода — нет."
    ),
    'en': (
        "Compactness rule: the answer ceiling is {limit} tokens (~{chars} "
        "characters), and you must stay well below it. A plain question — 2–4 "
        "sentences or 3–5 short bullets; “how it works / why” — roughly up to "
        "{half} characters; code only when the answer cannot work without it, and "
        "no more than 10 lines. No preambles, no restating the question, no "
        "recap of what you already said: one idea, one phrasing. Compactness "
        "never cuts content: names, numbers, file names, links and concrete "
        "decisions are mandatory, filler is not."
    ),
}

# Подсказка в результате инструмента последнего разрешённого раунда. Без неё
# модель продолжает звать инструменты до исчерпания раундов, и финальный ответ
# отдаёт фолбэк-раунд (инцидент 2026-11-29: четыре раунда ушли на list_* и
# get_blog_post, «статья» влезла только в обрезанный огрызок).
LAST_ROUND_HINT = {
    'ru': (
        "[Инструментальные раунды исчерпаны: следующим сообщением отвечай только "
        "текстом, без вызовов инструментов. Ответ по уже полученным данным; "
        "если он не помещается — первая законченная часть, без вопросов о "
        "продолжении в конце]"
    ),
    'en': (
        "[Tool rounds are exhausted: your next message must be text only, with no "
        "tool calls. Answer from the data you already have; if it does not fit, "
        "give the first complete part — with no closing question about continuing]"
    ),
}

# Служебная пометка об обрезке — только в копию истории (Redis), в UI и в `done`
# она не уходит. Иначе следующий ход читает обрезанный текст как полный.
TRUNCATION_NOTE = {
    'ru': 'ответ обрезан лимитом токенов — продолжения не было',
    'en': 'the answer was cut off by the token limit — it was never continued',
}

# Маркер незаконченной части (решение Константина 2026-11-29). Модель ставит его
# ровной строкой в конце ответа, когда сама остановилась на первой части
# (finish_reason='stop'). Флаг `truncated` строился только по finish=='length',
# поэтому осознанное деление на части не давало строки «Продолжить?» в UI:
# лог 2026-11-29 13:28 — 4 tool-раунда, finish=stop, 40387 токенов, truncated=false.
# Точное совпадение, не эвристика по фразам: срез идёт в done.text, в историю,
# в озвучку и в рендер при стриме.
PART_MARKER = {
    'ru': '[ПРОДОЛЖИТЬ]',
    'en': '[CONTINUE]',
}
PART_NOTE = {
    'ru': 'это была первая часть — материал не закончен, продолжения не было',
    'en': 'this was the first part — the material is not finished, it was never continued',
}

# Установка финального раунда после исчерпания инструментальных. Раньше звучала
# как «сформулируй КРАТКИЙ ответ» и шла с урезанным max_tokens=500 — любой
# развёрнутый запрос заведомо превращался в огрызок.
FINAL_ROUND_INSTRUCTION = {
    'ru': (
        'Сформулируй ответ на основе уже полученных данных, без вызовов '
        'инструментов. Если ответ не помещается целиком — дай первую законченную '
        'часть; вопросов о продолжении в конце не пиши.'
    ),
    'en': (
        'Give the answer from the data you already have, with no tool calls. '
        'If it does not fit, give the first complete part — and do not ask about '
        'continuing at the end.'
    ),
}


def _long_form_rules(lang: str) -> str:
    """Long-form rule with the real token ceiling from settings (env-driven)."""
    limit = settings.ROUTERAI_LLM_MAX_TOKENS
    return LONG_FORM_RULES[lang].format(
        limit=limit,
        chars=int(limit * 2.5),
        note=TRUNCATION_NOTE[lang],
        part_note=PART_NOTE[lang],
        marker=PART_MARKER[lang],
    )


def _compactness_rules(lang: str) -> str:
    """Compactness rule sized from the real ceiling so it never drifts from .env."""
    limit = settings.ROUTERAI_LLM_MAX_TOKENS
    chars = int(limit * 2.5)
    return COMPACTNESS_RULES[lang].format(
        limit=limit, chars=chars, half=chars // 2
    )


def _split_part_marker(text: str) -> tuple[str, bool]:
    """Separates the trailing "part not finished" marker from the answer text.

    Both marker spellings are accepted regardless of the UI language: after a
    handoff the model may mirror the marker it sees in the shared history.
    """
    stripped = text.rstrip()
    for marker in PART_MARKER.values():
        if stripped.endswith(marker):
            return stripped[: -len(marker)].rstrip(), True
    return text, False


def _history_note(truncated: bool, part: bool, lang: str) -> str:
    """Service note kept in its own field of the Redis history record (never shown).

    Two different notes: a cut by the token limit and a part the model stopped at
    by choice. The model needs to know its previous text was partial, but not
    that it was mechanically severed when it decided to split it itself.
    """
    if part:
        return PART_NOTE[lang]
    if truncated:
        return TRUNCATION_NOTE[lang]
    return ''


def _history_record(text: str, note: str) -> dict:
    """assistant-запись истории: тело реплики чистое, пометка — отдельным полем.

    Пометка об незавершённости обязательна: без неё следующий ход читает
    оборванный текст как законченную статью и отвечает «статья уже написана»
    (инцидент 2026-11-29). Приклеенная к телу (старый формат) она стала частью
    того, что модель видит как собственную реплику, и в ходе-продолжении
    переносилась в ответ дословно (расхождение A9) — поэтому поле отдельно, а в
    контекст модели она проектируется отдельным system-сообщением.
    """
    record = {'role': 'assistant', 'content': text}
    if note:
        record['note'] = note
    return record


# Литералы служебных пометок — то, что модель может процитировать из своей
# прошлой реплики. Срезается точным совпадением строки (внешние квадратные
# скобки факультативны: в старом формате они были частью склейки), без
# эвристики по словам — markdown-ссылка («[README](/docs/readme/)») целиком с
# литералом не совпадёт.
SERVICE_NOTE_LITERALS: tuple[str, ...] = (
    PART_NOTE['ru'], PART_NOTE['en'],
    TRUNCATION_NOTE['ru'], TRUNCATION_NOTE['en'],
)


def _strip_service_notes(text: str) -> tuple[str, str]:
    """Вырезает процитированные служебные пометки из текста ответа.

    Возвращает (чистый_текст, первую найденную пометку; '' если пометок не
    было). Флаг `truncated` вызывающий код по найденной пометке НЕ меняет:
    значителен только настоящий сигнал (finish=='length' или маркер части),
    иначе текст снова начнёт противоречить своему флагу (A9).
    """
    if not text:
        return text, ''
    found = ''
    kept: list[str] = []
    changed = False
    for line in text.split('\n'):
        bare = line.strip()
        if bare.startswith('[') and bare.endswith(']'):
            bare = bare[1:-1].strip()
        if bare in SERVICE_NOTE_LITERALS:
            found = found or bare
            changed = True
            continue
        kept.append(line)
    if not changed:
        return text, ''
    return '\n'.join(kept).strip(), found


def _service_note_marker(note: str, lang: str) -> str:
    """Служебная пометка реплики — отдельным system-сообщением сразу за ней.

    Тот же приём recency, что у маркеров смены персоны: сведения о состоянии
    идут внутрь истории рядом с текстом, которого касаются, но вне реплики
    модели — иначе она считает их своей фразой и цитирует (A9).
    """
    if lang == 'en':
        return (
            f"[SERVICE MARKER of the reply above: {note}. This line is the site's "
            f"note, not part of that reply — never copy it into your answer. That "
            f"reply was left unfinished: do not claim it was completed or already "
            f"sent; when asked to continue, resume exactly at the cut-off point.]"
        )
    return (
        f"[Служебная пометка к ответу выше: {note}. Это пометка сайта, а не часть "
        f"того ответа — никогда не переноси эту строку в свой текст. Тот ответ был "
        f"закончен не полностью: не утверждай, что он уже написан или отправлен; "
        f"по просьбе продолжить начинай ровно с места обрыва.]"
    )


def _execute_tool(name: str, arguments: dict[str, Any], lang: str = 'ru') -> str:
    """Execute a tool function and return the result as a string."""
    try:
        if name == "get_project_stats":
            from apps.projects.models import Project
            project = Project.objects.filter(pk=arguments["project_id"]).first()
            if not project:
                return json.dumps({"error": f"Проект {arguments['project_id']} не найден"})
            return json.dumps({
                "id": project.pk,
                "title": project.get_field('title', lang),
                "description": project.get_field('summary', lang),
                "technologies": project.technologies,
                "github_url": project.github_url,
                "views": project.views_count,
                "likes": project.likes_count,
            }, ensure_ascii=False)

        elif name == "list_projects":
            from apps.projects.models import Project
            projects = Project.objects.filter(visibility=Project.Visibility.PUBLIC)
            result = [
                {
                    'id': p.pk,
                    'title': p.get_field('title', lang),
                    'summary': p.get_field('summary', lang),
                    'technologies': p.technologies,
                    'github_url': p.github_url,
                }
                for p in projects
            ]
            return json.dumps(result, ensure_ascii=False)

        elif name == "list_blog_posts":
            from apps.blog.models import Post
            posts = Post.objects.filter(status=Post.Status.PUBLISHED).order_by('published_at')
            return json.dumps(
                [{'id': p.pk, 'title': p.get_field('title', lang), 'excerpt': p.get_field('excerpt', lang), 'published_at': str(p.published_at)}
                 for p in posts[:20]],
                ensure_ascii=False,
            )

        elif name == "search_blog_posts":
            from apps.blog.models import Post
            query = (arguments.get("query") or "").lower()
            posts = Post.objects.filter(status=Post.Status.PUBLISHED)
            filtered = [
                p for p in posts
                if query in p.get_field('title', 'ru').lower()
                or query in p.get_field('title', 'en').lower()
                or query in p.get_field('excerpt', 'ru').lower()
                or query in p.get_field('excerpt', 'en').lower()
                or any(query in tag.lower() for tag in p.tags)
            ]
            return json.dumps(
                [{'id': p.pk, 'title': p.get_field('title', lang), 'excerpt': p.get_field('excerpt', lang), 'published_at': str(p.published_at)}
                 for p in filtered[:10]],
                ensure_ascii=False,
            )

        elif name == "get_blog_post":
            from apps.blog.models import Post
            post = Post.objects.filter(pk=arguments["post_id"], status=Post.Status.PUBLISHED).first()
            if not post:
                return json.dumps({"error": f"Статья {arguments['post_id']} не найдена"})
            # Truncate content to avoid token overflow
            content = post.get_field('content', lang)[:3000]
            if len(post.get_field('content', lang)) > 3000:
                content += "\n\n[...контент урезан...]"
            return json.dumps({
                "id": post.pk,
                "title": post.get_field('title', lang),
                "content": content,
                "tags": post.tags,
            }, ensure_ascii=False)

        elif name == "fetch_context7_docs":
            # On-demand Context7 lookup: the auto-injected topic covers only the
            # module's own stack, adjacent libraries (CORS, throttling, ...) are
            # fetched here. search() caches per topic in Redis (6h) and swallows
            # API failures -> empty result is handled below, not raised.
            topic = (arguments.get("topic") or "").strip()[:120]
            if not topic:
                return json.dumps({"error": "topic required"}, ensure_ascii=False)
            from .context7 import get_context7_client
            docs = get_context7_client().search(topic, context_ids=None, max_tokens=800)
            if not docs:
                return json.dumps({
                    "topic": topic,
                    "docs": "",
                    "instruction": (
                        "Документация по этой теме не найдена или источник недоступен. "
                        "НЕ выдумывай — ответь из своей памяти и честно скажи, что "
                        "свежая документация сейчас недоступна."
                    ),
                }, ensure_ascii=False)
            return json.dumps({"topic": topic, "docs": docs}, ensure_ascii=False)

        else:
            return json.dumps({"error": f"Неизвестная функция: {name}"})

    except Exception as e:
        logger.error(f"Tool execution error ({name}): {e}")
        # Инструктивный error-пейлоад: при сбое БД/зависимостей модель иначе
        # «закрывает» ошибку выдуманными данными (инцидент 2026-11-19: во время
        # падения Postgres список статей был дописан воображением).
        return json.dumps(
            {
                "error": str(e),
                "instruction": (
                    "Данные получить не удалось (служба временно недоступна). "
                    "НЕ выдумывай списки, названия и ID — честно сообщи, что "
                    "информацию сейчас получить не удалось."
                ),
            },
            ensure_ascii=False,
        )


class AIAgent:
    """
    AI Agent with RAG, function calling, and session memory.
    """

    def __init__(self, session, lang: str = 'ru', module_slug: str = ''):
        self.session = session
        self.lang = lang if lang in LANGUAGE_INSTRUCTIONS else 'ru'
        self.client = RouterAIClient()
        self.rag = RAGService()
        self.module_slug = module_slug or None
        self.module = None
        # Напоминание об анонсе передачи: ставится в _handoff_marker при смене
        # персоны, дописывается к tool-результатам (recency-бустер).
        self._handoff_reminder = ''
        if self.module_slug:
            from apps.ai_agent.models import AgentModule
            self.module = AgentModule.objects.filter(
                slug=self.module_slug, is_active=True
            ).first()

    def _get_history_key(self) -> str:
        return f"chat_history:{self.session.session_id}"

    def _tools(self):
        """Инструменты текущей персоны: у координатора — только activate_module
        (состав портфолио — блок «Карта» в промпте, предметные вопросы — к
        специалистам), у специалистов — полный набор."""
        if self.module_slug == COORDINATOR_SLUG:
            return COORDINATOR_TOOLS
        return TOOLS

    def _portfolio_map(self) -> str:
        """Компактная карта портфолио для промпта координатора.

        Собирается из БД каждый ход (два мелких SELECT'а, миллисекунды) — без
        кэша и signals: после правок в Admin блок никогда не отстаёт от факта,
        а LLM-раунд и так доминирует по латентности.
        """
        from apps.projects.models import Project
        from apps.blog.models import Post

        project_lines = []
        projects = Project.objects.filter(
            visibility=Project.Visibility.PUBLIC,
        ).order_by('-is_featured', 'title_ru')
        for p in projects:
            title = p.get_field('title', self.lang)
            summary = re.sub(r'\s+', ' ', p.get_field('summary', self.lang)).strip()[:150]
            star = ' ★' if p.is_featured else ''
            project_lines.append(f'- {title}{star} — {summary}' if summary else f'- {title}{star}')

        post_lines = []
        posts = Post.objects.filter(status=Post.Status.PUBLISHED).order_by('-published_at')
        for post in posts:
            date = post.published_at.strftime('%Y-%m') if post.published_at else ''
            post_lines.append(
                f'- {post.get_field("title", self.lang)} (статья, {date})' if date
                else f'- {post.get_field("title", self.lang)} (статья)'
            )

        if not project_lines and not post_lines:
            return ''

        lines = [
            'Карта портфолио (свежие данные из БД, обновляется каждый ход; '
            '★ — избранные проекты на главной):',
            f'Проекты ({len(project_lines)}):',
            *project_lines,
        ]
        if post_lines:
            lines += ['', f'Статьи ({len(post_lines)}):', *post_lines]
        return '\n'.join(lines)

    def _load_history(self) -> list[dict]:
        """Load conversation history from Redis — the only dialogue copy.

        Раньше был фолбэк в PostgreSQL: после протухания TTL бот «помнил»
        диалог из БД вечно. Это противоречило заявленному сроку хранения и
        минимизации 152-ФЗ, поэтому фолбэк убран: протухшая история =
        чистое начало.
        """
        key = self._get_history_key()
        history = cache.get(key)
        if not history:
            return []
        return self._normalize_history(history[-settings.MAX_CHAT_HISTORY:])

    def _normalize_history(self, history: list[dict]) -> list[dict]:
        """Пометки старого формата переносим из тела реплики в поле `note`.

        Формат записи менялся на «чистый content + отдельное поле», а сессии
        живут до CHAT_SESSION_TTL: в них пометка всё ещё приклеена к тексту, и
        модель продолжает цитировать её в продолжении (A9). Один прогон на
        загрузку, повторный — no-op. `truncated` при этом не восстанавливаем:
        флаг уже отдан клиенту в том ходе, и задним числом менять его нельзя.
        """
        normalized: list[dict] = []
        changed = False
        for message in history:
            if message.get('role') == 'assistant' and not message.get('note'):
                clean, note = _strip_service_notes(message.get('content') or '')
                if note:
                    message = {**message, 'content': clean, 'note': note}
                    changed = True
            normalized.append(message)
        if changed:
            self._save_history(normalized)
        return normalized

    def _model_messages(self, history: list[dict]) -> list[dict]:
        """Историю — в сообщения модели: служебное поле реплики = system-маркер.

        Ключ `note` нельзя отдавать API как есть (постороннее поле в сообщении),
        а в тело реплики пометка не возвращается намеренно. Поэтому реплика с
        пометкой получает system-сообщение сразу после себя — тот же приём, что
        у `_handoff_marker`/`_anti_echo_marker`.
        """
        messages: list[dict] = []
        for message in history:
            messages.append({
                'role': message.get('role'),
                'content': message.get('content') or '',
            })
            note = message.get('note') or ''
            if note:
                messages.append({
                    'role': 'system',
                    'content': _service_note_marker(note, self.lang),
                })
        return messages

    def _save_history(self, history: list[dict]):
        """Save conversation history to Redis with TTL."""
        key = self._get_history_key()
        # Keep only the most recent N messages
        trimmed = history[-settings.MAX_CHAT_HISTORY:]
        cache.set(key, trimmed, settings.CHAT_SESSION_TTL)

    def _fetch_context7_docs(self) -> str:
        """Fresh library docs for the active module (best-effort, Redis-cached).

        Runs in parallel with RAG retrieval; the cache in Context7Client.search
        makes repeat calls (and the post-handoff rebuild) nearly free.
        """
        if not self.module:
            return ''
        topic = MODULE_CONTEXT7_TOPIC.get(self.module_slug)
        if not topic:
            return ''
        try:
            docs = get_context7_client().search(topic, context_ids=None, max_tokens=800)
            if docs:
                logger.info(
                    f"Context7: {len(docs)} chars "
                    f"(topic={topic!r}, module={self.module_slug})"
                )
            return docs or ''
        except Exception as e:
            logger.warning(f"Context7 REST lookup failed: {e}")
            return ''

    def _context7_awareness(self, context7_docs: str) -> str:
        """Per-turn Context7 access statement for the active persona.

        The model does not see Context7 in TOOLS, so without this rule it
        denies access while auto-injected docs sit in its own prompt.
        """
        topic = MODULE_CONTEXT7_TOPIC.get(self.module_slug) if self.module_slug else None
        if topic and context7_docs:
            state = 'connected'
        elif topic:
            state = 'unavailable'
        else:
            state = 'no_access'
        return CONTEXT7_AWARENESS[self.lang][state].format(topic=topic or '')

    def _stack_facts(self) -> str:
        """Verified stack facts for the prompt (see STACK_FACTS).

        AI-config lines are read from settings so they never drift from .env;
        the module TTS voice comes from the DB (Admin-editable).
        """
        if self.lang == 'en':
            ai_lines = [
                f"- Chat LLM: {settings.ROUTERAI_LLM_MODEL}.",
                f"- Embeddings: {settings.ROUTERAI_EMBEDDINGS_MODEL}, 1024 dimensions.",
                f"- TTS (voice output): {settings.ROUTERAI_TTS_MODEL}, "
                f"{settings.ROUTERAI_TTS_FORMAT.upper()} format; the global assistant's "
                f"voice — {settings.ROUTERAI_TTS_VOICE}.",
                f"- STT (speech recognition): {settings.ROUTERAI_STT_MODEL}.",
                f"- RAG: ~800-character chunks, top-{settings.RAG_TOP_K} by relevance; "
                f"chat history — up to {settings.MAX_CHAT_HISTORY} messages, stored in "
                f"Redis and auto-deleted within {settings.CHAT_RETENTION_HOURS} hours; "
                f"visitor personal data is masked before it reaches the model.",
            ]
            if self.module and self.module.tts_voice:
                ai_lines.append(
                    f"- Your module's TTS voice ({self.module.code_name}): "
                    f"{self.module.tts_voice}."
                )
        else:
            ai_lines = [
                f"- LLM чата: {settings.ROUTERAI_LLM_MODEL}.",
                f"- Эмбеддинги: {settings.ROUTERAI_EMBEDDINGS_MODEL}, 1024 измерения.",
                f"- TTS (озвучка): {settings.ROUTERAI_TTS_MODEL}, "
                f"формат {settings.ROUTERAI_TTS_FORMAT.upper()}; голос глобального "
                f"ассистента — {settings.ROUTERAI_TTS_VOICE}.",
                f"- STT (распознавание речи): {settings.ROUTERAI_STT_MODEL}.",
                f"- RAG: чанки ~800 символов, top-{settings.RAG_TOP_K} по релевантности; "
                f"история чата — до {settings.MAX_CHAT_HISTORY} сообщений, хранится в "
                f"Redis и автоматически удаляется в пределах {settings.CHAT_RETENTION_HOURS} "
                f"часов; персональные данные посетителей маскируются до отправки в модель.",
            ]
            if self.module and self.module.tts_voice:
                ai_lines.append(
                    f"- Голос TTS твоего модуля ({self.module.code_name}): "
                    f"{self.module.tts_voice}."
                )
        return STACK_FACTS[self.lang].format(ai_facts='\n'.join(ai_lines) + '\n')

    def _build_system_prompt(self, user_message: str, rag_context: str, context7_docs: str = '') -> str:
        """System prompt for the currently active persona.

        SKILL of the active module (or the global SYSTEM_PROMPT) + markdown
        rules + language, RAG context and fresh Context7 docs. Re-called
        after activate_module so the next LLM round answers as the new persona.
        """
        if self.module and self.module.system_prompt_ru:
            base_prompt = self.module.get_field('system_prompt', self.lang)
        else:
            base_prompt = SYSTEM_PROMPT

        system_prompt = base_prompt + '\n' + MARKDOWN_FORMAT_INSTRUCTIONS + '\n' + LANGUAGE_INSTRUCTIONS[self.lang]

        # Verified stack facts (AI config read from settings — never drifts).
        system_prompt += "\n\n" + self._stack_facts()

        if rag_context:
            system_prompt += f"\n\nКонтекст с сайта (по релевантности):\n\n{rag_context}"

        # Fresh library docs (Context7 REST) are fetched in parallel with RAG
        # in process_message and passed in; cached per topic in Context7Client.
        if context7_docs:
            topic = MODULE_CONTEXT7_TOPIC.get(self.module_slug)
            system_prompt += (
                f"\n\nСвежая документация (Context7, {topic}):\n\n{context7_docs}"
            )

        # Context7 self-awareness: states the actual access mode for this
        # persona this turn (see CONTEXT7_AWARENESS).
        system_prompt += "\n\n" + self._context7_awareness(context7_docs)

        # Data guard: no invented projects/articles.
        if self.module_slug == COORDINATOR_SLUG:
            # Координатор: состав — из блока «Карта портфолио» (свежая БД),
            # предметные детали — через activate_module к специалисту.
            system_prompt += "\n\n" + COORDINATOR_RULES[self.lang]
            portfolio_map = self._portfolio_map()
            if portfolio_map:
                system_prompt += "\n\n" + portfolio_map
        else:
            system_prompt += "\n\n" + DATA_RULES[self.lang]
        # Анонс чужой персоны без activate_module: текст выглядит как ответ
        # другого модуля, а голос и имя отвечающего берутся из активного.
        system_prompt += "\n\n" + HANDOFF_RULES[self.lang]
        system_prompt += "\n\n" + PRIVACY_RULES[self.lang]

        # Naming guard: prevent conflating module names with the project name.
        system_prompt += "\n\n" + NAMING_RULES[self.lang]

        # Long-form guard: real token ceiling + parts instead of a silent cut.
        system_prompt += "\n\n" + _long_form_rules(self.lang)
        # Объём ответа держим ниже потолка: иначе развёрнутый запрос упирается в
        # limit и теряет хвост, а короткий вопрос раздувается до простыни.
        system_prompt += "\n\n" + _compactness_rules(self.lang)

        # Style restatement near the end of the prompt (recency effect).
        system_prompt += "\n\n" + STYLE_RULES[self.lang]

        # Persona anchor at the very end of the prompt (see PERSONA_ANCHORS).
        if self.module:
            system_prompt += "\n\n" + PERSONA_ANCHORS[self.lang].format(
                code_name=self.module.code_name
            )
        return system_prompt

    def _activate_module(self, slug: str) -> str:
        """activate_module tool: switch the active persona mid-conversation."""
        if not slug:
            return json.dumps({'error': 'module_slug required'}, ensure_ascii=False)
        if slug == self.module_slug:
            name = self.module.code_name if self.module else slug
            return json.dumps({'status': 'already_active', 'module': name}, ensure_ascii=False)
        from apps.ai_agent.models import AgentModule
        module = AgentModule.objects.filter(slug=slug, is_active=True).first()
        if not module:
            return json.dumps({'error': f'unknown module: {slug}'}, ensure_ascii=False)
        self.module = module
        self.module_slug = slug
        logger.info(f"Agent activated module: {slug}")
        return json.dumps({
            'status': 'activated',
            'module': module.code_name,
            'instruction': (
                f'Модуль {module.code_name} активирован. Ответь пользователю '
                'от лица этого модуля — в его роли, стиле и компетенциях. '
                'Первым предложением (одна фраза) объяви передачу от первого '
                'лица: «этот вопрос лежит в плоскости моей компетенции, и '
                f'PRIME COORDINATOR передал мне диалог — я {module.code_name}». '
                'О себе говори «моя компетенция», «передал мне», «я …» — '
                'никогда не обращайся к себе во втором лице («твоей '
                'компетенции», «передал тебе»): текст идёт в чат от того, кто '
                'отвечает.'
            ) if self.lang != 'en' else (
                f'Module {module.code_name} is now active. Answer the user in '
                'that module\'s role, style and competencies. Open with one '
                'phrase announcing the handoff, in the first person: "this '
                'question falls within my area of competence, and PRIME '
                f'COORDINATOR has passed the dialogue to me — I am '
                f'{module.code_name}". Never address yourself in the second '
                'person ("your competence", "passed to you") — the text is '
                'spoken by the agent who is answering.'
            ),
        }, ensure_ascii=False)

    def _handoff_marker(self, prev_slug: str) -> str:
        """History-level persona reset, injected when the active module switched.

        The end-of-system-prompt anchor loses to conversation recency when the
        history already contains another agent's self-introductions
        («Я — PRIME COORDINATOR»…), so the switch must be stated inside the
        history itself, immediately before the user's new message.
        """
        from apps.ai_agent.models import AgentModule
        prev_name = prev_slug
        if prev_slug == 'prime-coordinator':
            prev_name = 'PRIME COORDINATOR'
        else:
            prev_module = AgentModule.objects.filter(slug=prev_slug).first()
            if prev_module:
                prev_name = prev_module.code_name
        name = self.module.code_name
        # Короткий вариант анонса для tool-результатов: маркер в начале
        # истории проигрывает recency tool-раундам, и без повторения в конце
        # контекста модель пропускала объявление передачи (проверено E2E).
        is_coordinator = self.module_slug == 'prime-coordinator'
        if self.lang == 'en':
            self._handoff_reminder = (
                'Start your reply with the one-phrase announcement, in the '
                'first person, that the dialogue has returned to me, the '
                'coordinator'
                if is_coordinator else
                'Start your reply with the one-phrase handoff announcement in '
                'the first person — "the question is within my competence, '
                f'the coordinator passed the dialogue to me — I am {name}" — '
                'then introduce yourself; never write "your competence" or '
                '"passed to you"'
            )
        else:
            self._handoff_reminder = (
                'Начни ответ одной фразой-анонсом от первого лица: диалог '
                'вернулся ко мне, координатору'
                if is_coordinator else
                'Начни ответ одной фразой-анонсом передачи от первого лица — '
                f'«вопрос в моей компетенции, координатор передал мне диалог '
                f'— я {name}» — и представлением; никогда не пиши «твоей '
                'компетенции» или «передал тебе»'
            )
        # Анонс передачи: смена персоны (роутером или activate_module) не
        # должна быть незаметной — первый ответ обязан одной фразой объявить
        # переход (инцидент 2026-11-20: «вектор» молча переключил HYPER DRIVE
        # на NEURAL SYNC, пользователь услышал смену голоса без объяснений).
        # Фраза-анонс пишется от первого лица: модель копирует формулировку
        # дословно, поэтому второе лицо в инструкции («твоей компетенции,
        # передал тебе») попадало в ответ пользователю (2026-11-27).
        if self.module_slug == 'prime-coordinator':
            announce = (
                'В первом предложении (одна фраза, до сути ответа) кратко сообщи '
                'пользователю от первого лица, что диалог вернулся ко мне, '
                'координатору.'
            )
        else:
            announce = (
                'В первом предложении (одна фраза, до сути ответа) ОБЯЗАТЕЛЬНО '
                'объяви передачу — первой строкой, дословно в этом лице: «Этот '
                'вопрос лежит в плоскости моей компетенции, и PRIME '
                f'COORDINATOR передал мне диалог — я {name}». Говори о себе '
                '«моя компетенция», «передал мне», «я '
                f'{name}»; запрещается обращаться к себе во втором лице '
                '(«твоей компетенции», «передал тебе») — этот текст читает '
                'пользователь, его произносит отвечающий агент. Это '
                'единственное допустимое исключение из правила «начинай сразу '
                'с сути»: со второго предложения отвечай по делу.'
            )
        if self.lang == 'en':
            if self.module_slug == 'prime-coordinator':
                announce = (
                    'In your first sentence (one phrase, before the substance of '
                    'the answer) briefly tell the user, in the first person, that '
                    'the dialogue has returned to me, the coordinator.'
                )
            else:
                announce = (
                    'In your first sentence (one phrase, before the substance of '
                    'the answer) you MUST announce the handoff, in the first '
                    'person: "This question falls within my area of competence, '
                    'and PRIME COORDINATOR has passed the dialogue to me — I am '
                    f'{name}". Speak of yourself as "my competence", "passed to '
                    'me", "I am '
                    f'{name}"; never address yourself in the second person '
                    '("your competence", "passed to you") — the user reads this '
                    'text and it is spoken by the agent who is answering. This '
                    "is the only allowed exception to the 'start with the point' "
                    'rule: from the second sentence on, get to the matter.'
                )
            return (
                f"[SYSTEM AGENT SWITCH: the active agent is now {name}. "
                f"Earlier messages in this conversation may have been answered by "
                f"{prev_name} — do not continue that persona. From this message on "
                f"you are {name} and you must introduce yourself only as {name}. "
                f"{announce} The announcement belongs to this answer only: in a "
                f"turn where the agent has not changed, do not repeat it and do "
                f"not copy the first line of your previous reply.]"
            )
        return (
            f"[СИСТЕМНАЯ СМЕНА АГЕНТА: с этого сообщения активным агентом является "
            f"{name}. Предыдущие сообщения могли отвечать от лица {prev_name} — не "
            f"продолжайте и не повторяйте ту роль. С этого момента вы — {name}, "
            f"представляйте себя только так. {announce} Анонс передачи относится "
            f"только к этому ответу: в ходе, где агент не менялся, его не "
            f"повторять и первую строку своего предыдущего ответа не копировать.]"
        )

    # Анонс передачи кочует в ходы без смены персоны: модель копирует первую
    # строку собственного предыдущего ответа (E2E 2026-11-27 — оговорка в
    # STYLE_RULES и хвост маркера этому не противостояли). Признак — маркер
    # в истории на том же месте, где маркер смены: recency сильнее правил
    # системного промпта.
    HANDOFF_ECHO_MARKERS = (
        'передал мне диалог', 'вернулся ко мне', 'returned to me',
        'passed the dialogue to me',
    )

    def _anti_echo_marker(self, history: list[dict]) -> str:
        """Запрет повторять анонс передачи на ходе без смены агента."""
        if self.module is None:
            return ''
        last_assistant = next(
            (m for m in reversed(history) if m.get('role') == 'assistant'), None
        )
        if not last_assistant:
            return ''
        first_line = (last_assistant.get('content') or '').split('\n', 1)[0].lower()
        if not any(marker in first_line for marker in self.HANDOFF_ECHO_MARKERS):
            return ''
        name = self.module.code_name
        if self.lang == 'en':
            return (
                f"[NO AGENT SWITCH: you are still {name}, the active agent did not "
                f"change since the previous turn. Do not repeat the handoff "
                f"announcement and do not copy the first line of your previous "
                f"reply — start with the substance of the answer.]"
            )
        return (
            f"[СМЕНЫ АГЕНТА НЕ БЫЛО: активный агент по-прежнему {name}. Не повторяй "
            f"анонс передачи и не копируй первую строку своего предыдущего ответа — "
            f"начинай сразу с сути.]"
        )

    def _reconcile_claimed_persona(self, text: str) -> None:
        """Ответ выдал персону другого модуля — переключаем активного агента.

        Дрейф ролями (E2E 2026-11-28): QUANTUM SHIELD представился словами, а
        activate_module за ход не вызывался, поэтому серверный slug остался
        NEURAL SYNC — meta не менялся, и реплику озвучил голос Zephyr. Голос
        этого хода уже не вернуть (куски ушли в TTS), но имя отвечающего и
        голос следующих кусков и следующего хода должны соответствовать тексту.

        Ищем кодовое имя ПОСЛЕ маркера передачи: во фразе «PRIME COORDINATOR
        передал мне диалог — я QUANTUM SHIELD» говорящий назван после маркера,
        а имя до него — это тот, кто передаёт (его принимать за персону нельзя).
        """
        if self.module is None or not text:
            return
        first_line = (text.split('\n', 1)[0] or '').lower()
        positions = [first_line.find(m) for m in self.HANDOFF_ECHO_MARKERS if m in first_line]
        if not positions:
            return
        tail = first_line[min(positions):]
        from apps.ai_agent.models import AgentModule
        claimed = [
            (code_name, slug)
            for code_name, slug in AgentModule.objects.filter(is_active=True).values_list('code_name', 'slug')
            if code_name and slug != self.module_slug
            and re.search(re.escape(code_name.lower()), tail)
        ]
        if not claimed:
            return
        # Самое длинное имя: «PRIME COORDINATOR» не должно теряться рядом с
        # более короткими кодовыми именами.
        code_name, slug = max(claimed, key=lambda c: len(c[0]))
        logger.warning(
            f"persona mismatch: active={self.module_slug} reply speaks as {slug} "
            f"({code_name}) without activate_module"
        )
        self.module = AgentModule.objects.filter(slug=slug, is_active=True).first()
        self.module_slug = slug

    def _persist_active_module(self):
        """Remember which module answered this turn (drives the next handoff marker)."""
        current = self.module_slug or ''
        if self.session.active_module_slug != current:
            self.session.active_module_slug = current
            self.session.save(update_fields=['active_module_slug'])

    def _prepare(self, user_message: str) -> tuple[list[dict], list[dict], str, str]:
        """Shared setup for both reply paths (JSON and streaming).

        History + persona handoff marker + user message, parallel RAG/Context7
        retrieval, initial system prompt. Returns
        (messages, history, rag_context, context7_docs).
        """
        history = self._load_history()

        # Persona handoff: if the active module changed since the last turn,
        # state it inside the history (recency beats the system prompt).
        prev_slug = self.session.active_module_slug or ''
        if self.module and prev_slug and prev_slug != self.module_slug and history:
            history.append({'role': 'system', 'content': self._handoff_marker(prev_slug)})
        else:
            anti_echo = self._anti_echo_marker(history)
            if anti_echo:
                history.append({'role': 'system', 'content': anti_echo})

        history.append({'role': 'user', 'content': user_message})

        # RAG retrieval and Context7 docs in parallel — both depend only on
        # the user message / active module; uncached Context7 adds ~2s.
        # Тайминг prepare — диагностика задержек: RAG-эмбеддинг/Context7 здесь,
        # всё остальное — в LLM-раундах ниже (строки «prepare:» и «LLM round:»).
        t_prepare = time.time()
        with ThreadPoolExecutor(max_workers=2) as pool:
            rag_future = pool.submit(self.rag.search_similar, user_message)
            docs_future = pool.submit(self._fetch_context7_docs)
            rag_chunks = rag_future.result()
            context7_docs = docs_future.result()
        context = self.rag.build_context(rag_chunks)

        # System prompt is re-built after activate_module so the next LLM
        # round answers as the new persona.
        messages = [
            {'role': 'system', 'content': self._build_system_prompt(user_message, context, context7_docs)}
        ] + self._model_messages(history)
        logger.info(
            f"prepare: {time.time() - t_prepare:.1f}s "
            f"(system prompt ~{len(messages[0]['content'])} chars, history {len(history) - 1} msgs)"
        )
        return messages, history, context, context7_docs

    def process_message(self, user_message: str) -> tuple[str, int]:
        """
        Process a user message and return the AI response.

        Returns:
            (response_text, total_tokens_used)
        """
        messages, history, context, _docs = self._prepare(user_message)

        # Глобальный суточный бюджет: зарезервировать запрос до LLM-вызова,
        # токены — учесть в конце (check_daily_budget уже отработал в вьюхе).
        claim_request()

        # Call LLM with tools (max 3 rounds of tool calling)
        total_tokens = 0
        max_tool_rounds = 3

        for _round in range(max_tool_rounds + 1):
            t_round = time.time()
            response = self.client.chat_completion_with_tools(
                messages=messages,
                tools=self._tools(),
            )

            choice = response.choices[0]
            total_tokens += response.usage.total_tokens if response.usage else 0
            prompt_tokens = response.usage.prompt_tokens if response.usage else 0
            logger.info(
                f"LLM round: {time.time() - t_round:.1f}s "
                f"(prompt ~{prompt_tokens} tokens, tool_calls={len(choice.message.tool_calls or [])})"
            )

            # If no tool calls, we have the final answer
            if not choice.message.tool_calls:
                assistant_text = choice.message.content or ''
                # finish_reason=='length' — генерация упёрлась в потолок токенов.
                # Раньше такая обрезка не оставляла следа ни в логе, ни в
                # истории, и следующий ход выдавал обрезанный огрызок за
                # полностью написанную статью (инцидент 2026-11-29).
                truncated = choice.finish_reason == 'length'
                if truncated:
                    logger.warning("LLM answer truncated by max_tokens (sync path)")
                # Эхо служебной пометки (A9): в ходе-продолжении модель
                # переносит строку о незавершённости из своей прошлой реплики в
                # текст. Срезаем до маркера части: иначе пометка дожила бы до
                # `done`, истории и озвучки. Флаг truncated по цитате не меняется.
                assistant_text, echoed_note = _strip_service_notes(assistant_text)
                if echoed_note:
                    logger.info(f"stripped echoed service note (sync path): {echoed_note}")
                # Маркер части: модель остановилась добровольно (finish='stop'),
                # но материал не закончен — интерфейс обязан предложить
                # продолжение так же, как при обрезке потолком.
                assistant_text, part = _split_part_marker(assistant_text)
                if part:
                    logger.info("answer ended at a part marker (sync path)")
                truncated = truncated or part
                self._reconcile_claimed_persona(assistant_text)
                history.append(_history_record(
                    assistant_text, _history_note(truncated, part, self.lang)
                ))
                self._save_history(history)
                self._persist_active_module()
                record_tokens(total_tokens)
                return assistant_text, total_tokens

            # Process tool calls
            messages.append(choice.message.model_dump())

            slug_before = self.module_slug
            for tool_call in choice.message.tool_calls:
                func_name = tool_call.function.name
                try:
                    func_args = json.loads(tool_call.function.arguments)
                except json.JSONDecodeError:
                    func_args = {}

                logger.info(f"Agent calling tool: {func_name}({func_args})")
                if func_name == 'activate_module':
                    result = self._activate_module(func_args.get('module_slug', ''))
                else:
                    result = _execute_tool(func_name, func_args, lang=self.lang)
                # Recency-бустер анонса передачи: на ходах со сменой персоны
                # напоминание дописывается к результату каждого tool, чтобы
                # не проигрывать tool-раундам в конце контекста.
                if self._handoff_reminder:
                    result += f' [{self._handoff_reminder}]'
                # Последний разрешённый раунд: иначе модель зовёт инструменты до
                # исчерпания лимита, и отвечает фолбэк-раунд с урезанным бюджетом.
                if _round == max_tool_rounds:
                    result += f' {LAST_ROUND_HINT[self.lang]}'

                messages.append({
                    'role': 'tool',
                    'tool_call_id': tool_call.id,
                    'content': result,
                })

            # activate_module may have swapped the persona mid-request:
            # rebuild the system prompt so the next round answers as the new module.
            if self.module_slug != slug_before:
                messages[0] = {
                    'role': 'system',
                    'content': self._build_system_prompt(
                        user_message, context, self._fetch_context7_docs()
                    ),
                }

        # If we exit the loop without a final answer, generate one
        final_messages = messages + [
            {'role': 'user', 'content': FINAL_ROUND_INSTRUCTION[self.lang]}
        ]
        final_text, final_tokens = self.client.chat_completion(messages=final_messages)
        total_tokens += final_tokens
        # Тот же формат записи, что в основном пути: чистое тело + поле `note`.
        # Фолбэк-раунд отвечает без finish_reason, поэтому незавершённость здесь
        # видна только по маркеру части (или по процитированной пометке — она не
        # должна осесть в истории и удвоиться на следующем ходе).
        final_text, echoed_note = _strip_service_notes(final_text)
        if echoed_note:
            logger.info(f"stripped echoed service note (sync fallback): {echoed_note}")
        final_text, part = _split_part_marker(final_text)
        self._reconcile_claimed_persona(final_text)
        history.append(_history_record(
            final_text, _history_note(False, part, self.lang)
        ))
        self._save_history(history)
        self._persist_active_module()
        record_tokens(total_tokens)
        return final_text, total_tokens

    def process_message_stream(self, user_message: str):
        """Streaming variant of process_message: yields (event, data) tuples.

        Events: meta (active slug; repeated after activate_module), delta
        (answer text fragments), done (authoritative final text/slug/tokens),
        error. Tool rounds are accumulated silently — only answer text is
        streamed. History is persisted even on client disconnect
        (GeneratorExit runs the finally block).
        """
        # Глобальный суточный бюджет: зарезервировать запрос до LLM-вызова
        # (check_daily_budget уже отработал в вьюхе; токены — в finally).
        claim_request()
        messages, history, context, _docs = self._prepare(user_message)
        # Сохраняем пользовательское сообщение сразу: при ошибке LLM диалог
        # не должен «терять» вопрос (раньше вьюха писала его в БД до
        # обработки, теперь история живёт только в Redis).
        self._save_history(history)
        yield 'meta', {'module_slug': self.module_slug or ''}

        total_tokens = 0
        max_tool_rounds = 3
        assistant_text = ''
        # Что реально показалось пользователю: текст бывает и в tool-раундах
        # (модель комментирует вызов), а раньше каждый раунд перезаписывал
        # assistant_text, и в `done`/историю попадал только текст последнего
        # раунда — всё показанное выше исчезало из чата и из памяти агента.
        visible_parts: list[str] = []
        # finish_reason нигде не читался: обрезка по потолку токенов была
        # невидимой (инцидент 2026-11-29 — «статья» оборвалась посреди фразы).
        truncated = False
        # Модель остановилась на первой части добровольно (маркер в конце текста).
        part = False
        # Диагностика задержек (та же, что «prepare:» и «LLM round:» в sync-пути):
        # UI ходит только здесь, поэтому без этих строк лог слепой.
        # TTFT — от запуска запроса до первого чанка с контентом/tool-вызовом:
        # именно он показывает, ждём ли мы в очереди провайдера или генерируем.
        t_stream_total = time.time()
        try:
            for _round in range(max_tool_rounds + 1):
                t_round = time.time()
                stream = self.client.chat_completion_stream(messages=messages, tools=self._tools())
                content_parts: list[str] = []
                tool_calls: dict[int, dict] = {}
                t_first = None
                round_tokens = 0
                round_finish = None
                for chunk in stream:
                    usage = getattr(chunk, 'usage', None)
                    if usage:
                        total_tokens += usage.total_tokens or 0
                        round_tokens = usage.total_tokens or 0
                    if not chunk.choices:
                        continue
                    if chunk.choices[0].finish_reason:
                        round_finish = chunk.choices[0].finish_reason
                    if t_first is None:
                        d0 = chunk.choices[0].delta
                        if d0 is not None and (d0.content or d0.tool_calls):
                            t_first = time.time()
                    delta = chunk.choices[0].delta
                    if delta is None:
                        continue
                    if delta.content:
                        content_parts.append(delta.content)
                        yield 'delta', {'text': delta.content}
                    for tc in delta.tool_calls or []:
                        slot = tool_calls.setdefault(tc.index, {'id': '', 'name': '', 'arguments': ''})
                        if tc.id:
                            slot['id'] = tc.id
                        if tc.function:
                            if tc.function.name:
                                slot['name'] = tc.function.name
                            if tc.function.arguments:
                                slot['arguments'] += tc.function.arguments

                round_text = ''.join(content_parts)
                if round_text:
                    visible_parts.append(round_text)
                assistant_text = round_text
                ttft = (t_first or time.time()) - t_round
                logger.info(
                    f"LLM round (stream {_round}): TTFT {ttft:.1f}s, "
                    f"round {time.time() - t_round:.1f}s "
                    f"(~{round_tokens} tokens, tool_calls={len(tool_calls)}, "
                    f"finish={round_finish or 'n/a'})"
                )
                if not tool_calls:
                    truncated = round_finish == 'length'
                    break

                # Tool round: replay the assistant message with its tool_calls
                messages.append({
                    'role': 'assistant',
                    'content': round_text or None,
                    'tool_calls': [
                        {
                            'id': tool_calls[i]['id'],
                            'type': 'function',
                            'function': {
                                'name': tool_calls[i]['name'],
                                'arguments': tool_calls[i]['arguments'],
                            },
                        }
                        for i in sorted(tool_calls)
                    ],
                })

                slug_before = self.module_slug
                for i in sorted(tool_calls):
                    tc = tool_calls[i]
                    try:
                        func_args = json.loads(tc['arguments'])
                    except json.JSONDecodeError:
                        func_args = {}
                    logger.info(f"Agent calling tool: {tc['name']}({func_args})")
                    if tc['name'] == 'activate_module':
                        result = self._activate_module(func_args.get('module_slug', ''))
                    else:
                        result = _execute_tool(tc['name'], func_args, lang=self.lang)
                    # Recency-бустер анонса передачи (см. process_message).
                    if self._handoff_reminder:
                        result += f' [{self._handoff_reminder}]'
                    # Последний разрешённый раунд: иначе модель зовёт инструменты
                    # до исчерпания лимита, и отвечает фолбэк-раунд.
                    if _round == max_tool_rounds:
                        result += f' {LAST_ROUND_HINT[self.lang]}'
                    messages.append({
                        'role': 'tool',
                        'tool_call_id': tc['id'],
                        'content': result,
                    })

                # activate_module may have swapped the persona mid-request:
                # tell the client (TTS voice) and rebuild the system prompt.
                if self.module_slug != slug_before:
                    yield 'meta', {'module_slug': self.module_slug or ''}
                    messages[0] = {
                        'role': 'system',
                        'content': self._build_system_prompt(
                            user_message, context, self._fetch_context7_docs()
                        ),
                    }
            else:
                # Loop exhausted without a final answer — force an answer round
                # (mirrors the non-streaming fallback), still streamed.
                messages.append({
                    'role': 'user',
                    'content': FINAL_ROUND_INSTRUCTION[self.lang],
                })
                content_parts = []
                round_finish = None
                # Отдельный отсчёт: t_round относится к последнему tool-раунду и
                # включал бы время исполнения инструментов. Без этой строки
                # финальный текстовый раунд в логе не виден вовсе — по нему
                # невозможно разобрать, чем именно закончился ход.
                t_fallback = time.time()
                for chunk in self.client.chat_completion_stream(messages=messages):
                    usage = getattr(chunk, 'usage', None)
                    if usage:
                        total_tokens += usage.total_tokens or 0
                    if chunk.choices and chunk.choices[0].finish_reason:
                        round_finish = chunk.choices[0].finish_reason
                    if chunk.choices and chunk.choices[0].delta and chunk.choices[0].delta.content:
                        content_parts.append(chunk.choices[0].delta.content)
                        yield 'delta', {'text': chunk.choices[0].delta.content}
                round_text = ''.join(content_parts)
                if round_text:
                    visible_parts.append(round_text)
                truncated = round_finish == 'length'
                logger.info(
                    f"LLM round (stream fallback): {time.time() - t_fallback:.1f}s "
                    f"(tool_calls=0, finish={round_finish or 'n/a'}, "
                    f"turn ~{total_tokens} tokens)"
                )

            # Ответ целиком — всё показанное за ход, а не только последний раунд.
            assistant_text = ''.join(visible_parts)
            # Эхо служебной пометки (A9): цитату из своей прошлой реплики режем
            # первой — иначе она спрячет маркер части и доживёт до `done` и
            # истории. `truncated` по ней не ставим: настоящего сигнала не было,
            # и противоречивое состояние A9 вернулось бы в новом виде.
            assistant_text, echoed_note = _strip_service_notes(assistant_text)
            if echoed_note:
                logger.info(f"stripped echoed service note (stream path): {echoed_note}")
            # Служебный маркер части срезаем здесь: в `done` и в историю он попадать
            # не должен. `delta` его уже отдали клиенту — хвост прячет фронтенд,
            # озвучка снимает его в стриппере.
            assistant_text, part = _split_part_marker(assistant_text)
            truncated = truncated or part
            if part:
                logger.info("answer ended at a part marker (stream path)")
            if truncated:
                logger.warning("answer unfinished (stream path)")
            logger.info(
                f"stream done: {time.time() - t_stream_total:.1f}s total, {total_tokens} tokens"
                + (' (unfinished)' if truncated else '')
            )
            # Slug в `done` авторитетен для клиента (голос оставшихся кусков),
            # поэтому сверяем персону до события, а не только в finally.
            self._reconcile_claimed_persona(assistant_text)
            yield 'done', {
                'text': assistant_text,
                'module_slug': self.module_slug or '',
                'tokens_used': total_tokens,
                # Клиент по этому флагу ставит строку «Продолжить»: без него
                # оборванный ответ неотличим от целого. True и при обрезке
                # потолком, и при маркере части (модель остановилась сама).
                'truncated': truncated,
            }
        except Exception as e:
            # Время до сбоя — чтобы таймаут/обрыв провайдера было видно так же
            # явно, как медленные раунды (инцидент 2026-11-21: висели минуты).
            logger.error(
                f"AI agent stream error after {time.time() - t_stream_total:.1f}s: {e}"
            )
            yield 'error', {'error': 'AI service temporarily unavailable'}
        finally:
            if assistant_text:
                # Пометка об незавершённости уходит только в историю (Redis) и
                # только отдельным полем: иначе следующий ход считает оборванный
                # текст законченным ответом, а приклеенная к телу пометка
                # цитируется моделью в продолжении (A9). В нормальном пути
                # маркер и эхо уже срезаны выше, поэтому повторный срез здесь —
                # no-op; он нужен для обрыва mid-round, когда в assistant_text
                # ещё лежит сырой текст раунда.
                stored_text, _echoed_note = _strip_service_notes(assistant_text)
                stored_text, stored_part = _split_part_marker(stored_text)
                history.append(_history_record(
                    stored_text,
                    _history_note(truncated, part or stored_part, self.lang),
                ))
                self._save_history(history)
            self._persist_active_module()
            # Токены учитываем здесь: на успехе total_tokens — полный,
            # на обрыве клиента/ошибке — накопленная часть (без дублей).
            record_tokens(total_tokens)
