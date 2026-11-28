"""Deterministic module routing for the chat (the fast layer).

Resolution order (first hit wins):
1. an explicit module code name in the message  -> that module
2. agreement with a handoff the previous reply offered («да, хочу») -> that
   module, unless the message names another module's stack vocabulary
3. stack keywords (AgentModule.routing_keywords, admin-editable) -> best module
4. "return to the conductor" triggers («пока», «bye», «помощник»…) -> PRIME COORDINATOR
5. otherwise -> the pinned slug (empty means the global chat, which itself
   resolves to the PRIME COORDINATOR module when it exists)

The semantic layer ("call the one who knows backend architecture") lives in
the agent itself: the LLM answers as the active persona and may call the
activate_module tool to hand the dialogue to another agent mid-reply.
"""
import logging
import re

from apps.ai_agent.models import AgentModule

logger = logging.getLogger(__name__)

COORDINATOR_SLUG = 'prime-coordinator'

# "Bye / back to the assistant" phrases: end the module session and return
# the dialogue to the conductor. Code names take priority, so
# "пока, позови HYPER DRIVE" still switches to HYPER DRIVE.
GLOBAL_ASSIST_TRIGGERS = (
    r'\bпока\b',
    r'\bдо свидания\b',
    r'\bвыход\b',
    r'\bbye\b',
    r'\bgoodbye\b',
    r'neural[- ]?assist',
    r'нейро-?ассистент',
    r'\bпомощник\w*',
    r'\bassistant\b',
)

# Согласие на передачу, которую агент предложил в прошлом ответе. Такое
# сообщение не содержит ни кодового имени модуля, ни ключевого слова стека,
# поэтому без этого шага персона (и голос TTS — он берётся из module_slug)
# остаётся у предыдущего модуля: E2E 2026-11-28 «Да, хочу, и пусть ответит
# мне» оставило диалог у NEURAL SYNC, хотя QUANTUM SHIELD уже представился в
# тексте, а activate_module за весь день не вызывался ни разу (tool_calls=0).
AFFIRMATIVE_RE = re.compile(
    r'(?:^|[\s,!.])(да|ага|ну|хорошо|ладно|конечно|разумеется|давай|хочу|'
    r'yes|yeah|sure|please|okay|ok|go ahead)(?:$|[\s,!.?])',
    re.IGNORECASE,
)
# Только согласие без нового предмета: «да, и ещё про React» — это новый
# вопрос, его маршрутизируют ключевые слова.
AFFIRMATIVE_MAX_LEN = 60

# Предложение передачи в ответе агента: кодовое имя ищем рядом с этой
# лексикой, иначе обычный рассказ о другом модуле («QUANTUM SHIELD отвечает
# за безопасность») сойдёт за предложение его позвать.
HANDOFF_OFFER_MARKERS = (
    'передать', 'передам', 'передал', 'передан', 'позову', 'позвать',
    'подключу', 'подключить', 'пусть ответит', 'обращу', 'hand off',
    'handoff', 'pass the dialogue', 'bring in', 'let me hand', 'route you',
)

# Стартовые словари ключевиков: seed_modules заполняет ими пустое поле
# AgentModule.routing_keywords, роутер использует их как фолбэк когда поле в БД
# пусто. Единственный редактируемый список — значение в БД (Django Admin): оно
# действует немедленно и не затирается повторным сидом.
# Стем ищется с началом слова ("бэкенд" also hits "бэкендер", "бэкенде");
# keywords of 3 characters or less are matched as whole words ("AI", "БД", "UI").
# Стем должен быть началом слова: «согласие» ловило только именительный падеж,
# «согласи» покрывает «согласия/согласии»; то же с «вёрстк» вместо «вёрстка».
# Приставка ломает границу слова, поэтому «задеплоить» требует своего стема
# «задепло» — «депло» его не накрывает.
DEFAULT_ROUTING_KEYWORDS = {
    'hyper-drive': (
        'бэкенд', 'бекенд', 'бэкэнд', 'backend', 'python', 'питон', 'django',
        'drf', 'rest api', 'postgresql', 'postgres', 'база данных',
        'базы данных', 'бд', 'redis', 'celery', 'сервер', 'миграци',
        'эндпоинт', 'docker', 'compose', 'контейнер', 'nginx', 'депло',
        'задепло', 'orm', 'парсер', 'скрейп', 'асинхронн', 'очередь', 'git',
        # Гео-термины портфолио (большая часть проектов — spatial-пайплайны).
        # Только точные названия: общие «карта/гео/данные» перехватывали бы
        # каталожные вопросы, а состав каталога — зона координатора.
        'gdal', 'postgis', 'geodjango', 'qgis', 'osm', 'geojson', 'постгис',
    ),
    'quantum-shield': (
        'безопасн', 'security', 'защит', 'уязвимост', 'rate limit',
        'троттлинг', 'throttl', 'cors', 'csrf', 'https', 'ssl', '152-фз',
        'персональн', 'анонимн', 'авторизац', 'аутентификац', 'ddos',
        'приватн', 'конфиденц', 'маскир', 'pii', 'обезлич', 'шифр', 'хэш',
        'hash', 'пароль', 'секрет',
        # Юридическая лексика (152-ФЗ, реестры Роскомнадзора): без неё вопрос
        # «какие требования по передаче данных» не ловился ни одним ключевиком
        # и оставался у закреплённого модуля (E2E 2026-11-28). «Оператор» и
        # «обработка» сознательно не добавляем — они относятся к стеку БД и
        # data-проектов и перехватывали бы чужие диалоги.
        'реестр', 'роскомнадзор', 'пдн', 'согласи', 'соглаш', 'трансграничн',
        'локализаци', 'регулятор', 'законодательств', 'фз', 'штраф',
        'правовы',
    ),
    'neural-sync': (
        'искусственн', 'нейросет', 'rag', 'вектор',
        'эмбеддинг', 'embedding', 'llm', 'gpt', 'qwen', 'промпт', 'prompt',
        'машинн обучен', 'ml', 'context7', 'function calling', 'langchain',
        'ollama', 'трансформер',
        # Озвучка и распознавание речи — зона поддержки NEURAL SYNC: вопросы
        # «почему голос читает по-английски» и «глотает подчёркивания» раньше
        # доставались случайному модулю.
        'голос', 'озвучк', 'произнош', 'распознав', 'tts', 'stt', 'whisper',
        'speech',
    ),
    'omni-vision': (
        'фронтенд', 'frontend', 'react', 'next.js', 'nextjs', 'next js',
        'некст', 'typescript', 'ui', 'ux', 'интерфейс', 'вёрстк', 'верстк',
        'tailwind', 'css', 'html', 'анимаци', 'framer', 'motion', 'адаптив',
        'дизайн', 'компонент', 'three.js', '3d', 'svg', 'иконк', 'шрифт',
        'ssr',
    ),
}


def _parse_keywords(text: str) -> list[str]:
    return [part.strip() for part in re.split(r'[,;\n]+', text or '') if part.strip()]


def _keyword_score(message: str, keywords) -> tuple[int, int, str]:
    """Return (hits, longest_hit_length, first_hit) for a keyword list."""
    hits = 0
    longest = 0
    first_hit = ''
    for kw in keywords:
        kw = kw.lower()
        if len(kw) <= 3:
            pattern = rf'\b{re.escape(kw)}\b'
        else:
            pattern = rf'\b{re.escape(kw)}'
        if re.search(pattern, message, re.IGNORECASE):
            hits += 1
            longest = max(longest, len(kw))
            first_hit = first_hit or kw
    return hits, longest, first_hit


def is_affirmative(text: str) -> bool:
    """Короткое согласие («да, хочу», «sure, go ahead») без нового предмета."""
    text = (text or '').strip()
    if not text or len(text) > AFFIRMATIVE_MAX_LEN:
        return False
    return bool(AFFIRMATIVE_RE.search(text))


def detect_offered_handoff(prev_reply: str, modules) -> str:
    """Slug модуля, которого агент предложил позвать в прошлом ответе.

    Состояние выводится из самого диалога (отдельного ключа в Redis нет): как
    только ответ перестал предлагать передачу, шаг перестаёт срабатывать.
    Координатор исключён — «координатор передал мне диалог» есть в анонсе
    каждого специалиста и предлагал бы возврат к дирижёру.
    """
    if not prev_reply:
        return ''
    text = prev_reply.lower()
    if not any(marker in text for marker in HANDOFF_OFFER_MARKERS):
        return ''
    for code_name, slug, _ in sorted(modules, key=lambda m: len(m[0]), reverse=True):
        if code_name and slug != COORDINATOR_SLUG and re.search(
            re.escape(code_name.lower()), text
        ):
            return slug
    return ''


def _best_keyword_module(modules, user_message: str) -> tuple[str, str]:
    """Лучший модуль по ключевым словам: (slug, matched keyword).

    Ties are broken by the longer matched keyword, then by slug order
    (deterministic).
    """
    best_slug = ''
    best_score = (0, 0)
    best_kw = ''
    for code_name, slug, kw_text in sorted(modules, key=lambda m: m[1]):
        keywords = _parse_keywords(kw_text) or DEFAULT_ROUTING_KEYWORDS.get(slug, ())
        hits, longest, first_hit = _keyword_score(user_message, keywords)
        if hits and (hits, longest) > best_score:
            best_slug, best_score, best_kw = slug, (hits, longest), first_hit
    return best_slug, best_kw


def _coordinator_or_empty() -> str:
    """Empty chat resolves to the PRIME COORDINATOR module when it exists."""
    if AgentModule.objects.filter(slug=COORDINATOR_SLUG, is_active=True).exists():
        return COORDINATOR_SLUG
    return ''


def resolve_module_slug(user_message: str, pinned_slug: str = '', prev_reply: str = '') -> str:
    """Deterministic layer of module routing (see module docstring).

    prev_reply — последняя реплика ассистента: нужна для шага 2 (согласие на
    предложенную передачу). Решение логируется: без строки «routing:» разбор
    смены персоны превращается в часы чтения django.log.
    """
    modules = list(
        AgentModule.objects.filter(is_active=True)
        .values_list('code_name', 'slug', 'routing_keywords')
    )

    def decide(slug: str, reason: str) -> str:
        logger.info(f"routing: slug={slug or '-'} reason={reason}")
        return slug

    # 1. Explicit code name (longest first so "PRIME COORDINATOR" wins over
    #    shorter names when both appear).
    for code_name, slug, _ in sorted(modules, key=lambda m: len(m[0]), reverse=True):
        if code_name and re.search(re.escape(code_name), user_message, re.IGNORECASE):
            return decide(slug, f'code_name:{code_name}')

    keyword_slug, keyword_kw = _best_keyword_module(modules, user_message)

    # 2. «Да, хочу» on a handoff the previous reply offered. Before keywords:
    #    the agreement itself carries no stack vocabulary, and persona (and
    #    therefore the TTS voice) must switch before the first SSE meta event —
    #    a mid-reply activate_module is too late for chunks already spoken.
    #    Реплика с чужой стековой лексикой («да, и ещё про React») — новый
    #    вопрос, а не согласие: его маршрутизируют ключевые слова.
    offered = detect_offered_handoff(prev_reply, modules)
    if (offered and offered != pinned_slug and is_affirmative(user_message)
            and keyword_slug in ('', offered)):
        return decide(offered, f'affirmative:{offered}')

    # 3. Stack keywords.
    if keyword_slug:
        return decide(keyword_slug, f'keyword:{keyword_kw}')

    # 4. "Back to the conductor" triggers.
    for pattern in GLOBAL_ASSIST_TRIGGERS:
        if re.search(pattern, user_message, re.IGNORECASE):
            return decide(_coordinator_or_empty(), 'assist_trigger')

    # 5. Keep the pinned module (or fall back to the coordinator for the
    #    empty/global chat).
    return decide(pinned_slug or _coordinator_or_empty(), 'pinned')
