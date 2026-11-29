"""
Тесты детерминированного роутинга модулей (services/routing.py).

Чистые функции (скор ключевиков, «согласие», «передать, которую предложил
прошлый ответ») не требуют БД. resolve_module_slug и сверка персоны читают
AgentModule — помечены django_db (test-БД создаётся pytest-django).

Словарные кейсы «вопрос → ожидаемый модуль» держат лексику словарей: они же
проверяют, что каталожные вопросы (состав проектов/статей) не утягиваются к
специалистам и остаются у координатора.
"""
import pytest

from apps.ai_agent.models import AgentModule
from apps.ai_agent.services.agent import AIAgent
from apps.ai_agent.services.routing import (
    DEFAULT_ROUTING_KEYWORDS,
    _keyword_score,
    _parse_keywords,
    detect_offered_handoff,
    is_affirmative,
    resolve_module_slug,
)

# Формат как у values_list('code_name', 'slug', 'routing_keywords'): пустой
# текст ключевиков означает фолбэк на DEFAULT_ROUTING_KEYWORDS из кода.
MODULES = [
    ('PRIME COORDINATOR', 'prime-coordinator', ''),
    ('QUANTUM SHIELD', 'quantum-shield', ''),
    ('NEURAL SYNC', 'neural-sync', ''),
    ('HYPER DRIVE', 'hyper-drive', ''),
    ('OMNI VISION', 'omni-vision', ''),
]

# Предложение передачи в прошлом ответе агента (E2E 2026-11-28).
OFFER = 'Хотите, чтобы я передал диалог модулю QUANTUM SHIELD?'


@pytest.fixture()
def seeded_modules(db):
    """Пять активных модулей в test-БД; ключевики пустые → работают кодовые дефолты."""
    for code_name, slug, _ in MODULES:
        AgentModule.objects.create(slug=slug, code_name=code_name, name_ru=code_name)
    return MODULES


def test_affirmative_accepts_short_agreements():
    assert is_affirmative('Да, хочу')
    assert is_affirmative('давай')
    assert is_affirmative('Sure, go ahead')


def test_affirmative_rejects_refusals_and_topical_messages():
    assert not is_affirmative('')
    assert not is_affirmative('нет, не надо')
    assert not is_affirmative('расскажи про архитектуру RAG в этом проекте')
    # Согласие с новым предметом длиннее карточки согласия — это новый вопрос.
    assert not is_affirmative('да, но сначала подробно объясни, почему векторный поиск выбран')


def test_offered_handoff_requires_offer_vocabulary():
    assert detect_offered_handoff(OFFER, MODULES) == 'quantum-shield'
    # Рассказ о модуле — не предложение его позвать.
    assert detect_offered_handoff('QUANTUM SHIELD отвечает за безопасность.', MODULES) == ''
    assert detect_offered_handoff('', MODULES) == ''


def test_legal_question_hits_quantum_shield_keywords():
    """Юридическая лексика (реестры Роскомнадзора, ПДн) — профиль QUANTUM SHIELD."""
    message = 'В каком реестре Роскомнадзора я должен быть и какие требования к передаче ПДн?'
    hits, longest, first_hit = _keyword_score(message, DEFAULT_ROUTING_KEYWORDS['quantum-shield'])
    assert hits >= 2
    assert longest >= len('роскомнадзор')
    assert hits > _keyword_score(message, DEFAULT_ROUTING_KEYWORDS['neural-sync'])[0]


def test_stem_keywords_match_oblique_cases():
    """Стем = начало слова: «согласие»/«вёрстка» ловили только именительный падеж."""
    assert _keyword_score('какие требования к согласии',
                          DEFAULT_ROUTING_KEYWORDS['quantum-shield'])[2] == 'согласи'
    assert _keyword_score('почему у карточек нет вёрстки',
                          DEFAULT_ROUTING_KEYWORDS['omni-vision'])[2] == 'вёрстк'


@pytest.mark.django_db
def test_seed_writes_code_keywords_for_new_modules():
    """Сид не хранит свой список ключевиков — стартовые значения из routing.py.

    Раньше словарь лежал третьей копией в seed_modules.py и молча расходился с
    БД после правок в Admin. Теперь редактируемый список один (поле AgentModule,
    его читает роутер), а DEFAULT_ROUTING_KEYWORDS — только стартовые данные.
    """
    from django.core.management import call_command
    call_command('seed_modules', verbosity=0)
    for slug, code_keywords in DEFAULT_ROUTING_KEYWORDS.items():
        db_text = AgentModule.objects.get(slug=slug).routing_keywords
        assert {k.lower() for k in _parse_keywords(db_text)} == {
            k.lower() for k in code_keywords
        }, slug


@pytest.mark.django_db
def test_seed_keeps_admin_keyword_edits():
    """Правка ключевиков в Django Admin переживает повторный seed_modules."""
    from django.core.management import call_command
    call_command('seed_modules', verbosity=0)
    module = AgentModule.objects.get(slug='neural-sync')
    module.routing_keywords = 'свой ключевик'
    module.save(update_fields=['routing_keywords'])

    call_command('seed_modules', verbosity=0)

    module.refresh_from_db()
    assert module.routing_keywords == 'свой ключевик'


@pytest.mark.parametrize('message,expected', [
    ('на каком python написан бэкенд', 'hyper-drive'),
    ('как задеплоить сайт на reg.ru', 'hyper-drive'),
    ('в каком контейнере крутится celery', 'hyper-drive'),
    ('какой postgis использует проект про снимки', 'hyper-drive'),
    ('почему голос читает английские слова', 'neural-sync'),
    ('как устроена озвучка ответа', 'neural-sync'),
    ('как работает распознавание речи', 'neural-sync'),
    ('почему шрифт не грузится', 'omni-vision'),
    ('где вёрстка карточек проектов', 'omni-vision'),
    ('как устроен интерфейс HUD', 'omni-vision'),
    ('как маскируются телефон и почта', 'quantum-shield'),
    ('какие требования к согласию на передачу ПДн', 'quantum-shield'),
    ('какой штраф за утечку персональных данных', 'quantum-shield'),
])
def test_topical_question_routes_to_module(seeded_modules, message, expected):
    assert resolve_module_slug(message, 'prime-coordinator') == expected


@pytest.mark.parametrize('message', [
    'какие статьи есть в блоге?',
    'покажи проекты про спутниковые снимки',
    'расскажи про этот сайт',
    'сколько у тебя проектов и статей?',
])
def test_catalogue_question_stays_with_coordinator(seeded_modules, message):
    """Состав каталога — зона координатора: сюда не должны тянуть стековые ключи."""
    assert resolve_module_slug(message, 'prime-coordinator') == 'prime-coordinator'


def test_code_name_beats_other_layers(seeded_modules):
    assert resolve_module_slug('Займись-ка HYPER DRIVE', 'neural-sync') == 'hyper-drive'


def test_affirmative_takes_the_module_offered_in_prev_reply(seeded_modules):
    assert resolve_module_slug('Да, хочу', 'neural-sync', OFFER) == 'quantum-shield'


def test_affirmative_skipped_when_offered_module_already_active(seeded_modules):
    assert resolve_module_slug('Да, хочу', 'quantum-shield', OFFER) == 'quantum-shield'


def test_affirmative_with_new_subject_goes_to_keywords(seeded_modules):
    assert resolve_module_slug('да, и ещё про React', 'neural-sync', OFFER) == 'omni-vision'


def test_legal_question_moves_dialog_from_neural_sync(seeded_modules):
    message = 'Какие требования к реестрам Роскомнадзора при передаче ПДн?'
    assert resolve_module_slug(message, 'neural-sync') == 'quantum-shield'


def test_assist_trigger_returns_to_coordinator(seeded_modules):
    assert resolve_module_slug('Пока', 'neural-sync') == 'prime-coordinator'


def test_neutral_message_keeps_pinned_module(seeded_modules):
    assert resolve_module_slug('Доброе утро', 'hyper-drive') == 'hyper-drive'


@pytest.mark.parametrize('phrase', [
    'Продолжай',
    'Продолжи ровно с места обрыва',
    'давай дальше',
])
def test_continuation_turn_keeps_pinned_module(seeded_modules, phrase):
    """Ход-продолжение ведёт тот же модуль, чей голос уже звучал.

    Вторая часть обрезанной статьи не должна уходить координатору: в вьюхах
    закреплённый slug берётся из модуля, отвечавшего в прошлом ходе, если
    клиент сам его не прислал (E2E 2026-11-29: «Продолжай» после NEURAL SYNC
    дал ответ PRIME COORDINATOR — другим голосом).
    """
    assert resolve_module_slug(phrase, 'neural-sync') == 'neural-sync'


def _agent_as(slug: str) -> AIAgent:
    """Агент без конструктора: он поднимает Redis-сессию и RouterAI-клиент.

    Проверяемый метод читает только self.module, self.module_slug и БД.
    """
    agent = AIAgent.__new__(AIAgent)
    agent.module = AgentModule.objects.get(slug=slug)
    agent.module_slug = slug
    return agent


def test_reply_as_other_persona_switches_active_agent(seeded_modules):
    """Модель объявила чужую персону без activate_module — переключаем slug (голос)."""
    agent = _agent_as('neural-sync')
    agent._reconcile_claimed_persona(
        'NEURAL SYNC передал мне диалог — я QUANTUM SHIELD, специалист по защите данных.'
    )
    assert agent.module_slug == 'quantum-shield'
    assert agent.module.code_name == 'QUANTUM SHIELD'


def test_announcement_by_active_persona_changes_nothing(seeded_modules):
    agent = _agent_as('quantum-shield')
    agent._reconcile_claimed_persona(
        'PRIME COORDINATOR передал мне диалог — я QUANTUM SHIELD, специалист по защите данных.'
    )
    assert agent.module_slug == 'quantum-shield'


def test_plain_reply_changes_nothing(seeded_modules):
    agent = _agent_as('neural-sync')
    agent._reconcile_claimed_persona('RAG здесь работает поверх pgvector и кэша эмбеддингов.')
    assert agent.module_slug == 'neural-sync'
