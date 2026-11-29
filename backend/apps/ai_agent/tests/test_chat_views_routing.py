"""
Тесты выбора персоны в chat-вьюхах (views.py).

Инцидент 2026-11-29: «Продолжай» после обрезанной статьи NEURAL SYNC дал
ответ PRIME COORDINATOR — другим голосом. Причина: в роутер передавали
module_slug из тела запроса, а вызывающая сторона его не прислала → шаг
«pinned» ушёл к координатору. Вьюха обязана подставлять модуль, отвечавший
в прошлом ходе.

Redis-сессия, троттлинг и суточный бюджет отключены подменами: проверяется
ровно контракт «запрос → slug, с которым создан агент».
"""
import pytest
from rest_framework.test import APIRequestFactory

from apps.ai_agent import views
from apps.ai_agent.models import AgentModule

# session_id в сериализаторе — UUID, поэтому фейк использует валидный формат.
SESSION_ID = '00000000-0000-4000-8000-000000000001'


class FakeSession:
    """Сессия, отвечавшая прошлым ходом за NEURAL SYNC."""

    session_id = SESSION_ID
    active_module_slug = 'neural-sync'

    def touch(self):
        pass

    def save(self, update_fields=None):
        pass

    def last_assistant_text(self):
        return 'Продолжаю статью…\n[ответ обрезан лимитом токенов — продолжения не было]'


class FakeAgent:
    """Агент-заглушка: фиксируем slug, с которым вьюха его создала."""

    created = []

    def __init__(self, session, lang='ru', module_slug=''):
        FakeAgent.created.append(module_slug)
        self.module_slug = module_slug

    def process_message_stream(self, user_message):
        yield ('meta', {'module_slug': self.module_slug})
        yield ('done', {
            'text': 'вторая часть статьи',
            'module_slug': self.module_slug,
            'tokens_used': 10,
            'truncated': False,
        })

    def process_message(self, user_message):
        return ('вторая часть статьи', 10)


@pytest.fixture(autouse=True)
def isolate(monkeypatch, db):
    """Модули в test-БД, сессия/агент из фейков, троттлинг и бюджет выключены."""
    for code_name, slug in [
        ('PRIME COORDINATOR', 'prime-coordinator'),
        ('NEURAL SYNC', 'neural-sync'),
        ('QUANTUM SHIELD', 'quantum-shield'),
    ]:
        AgentModule.objects.create(slug=slug, code_name=code_name, name_ru=code_name)

    FakeAgent.created = []
    monkeypatch.setattr(views, 'AIAgent', FakeAgent)
    monkeypatch.setattr(views, 'verify_session', lambda ip_hash, session_id: FakeSession())
    monkeypatch.setattr(views, 'check_daily_budget', lambda: None)


def _post(path, payload):
    request = APIRequestFactory().post(path, payload, format='json')
    if path == '/stream/':
        # Троттлинг читает Redis (dev-счётчики чужих посетителей) — в тесте он мешает.
        view = views.ChatMessageStreamView.as_view(throttle_classes=[])
        response = view(request)
        b''.join(response.streaming_content)
    else:
        view = views.ChatMessageView.as_view(throttle_classes=[])
        view(request)


@pytest.mark.parametrize('path', ['/stream/', '/json/'])
def test_missing_client_pin_keeps_last_answered_module(path):
    """Пустой module_slug в запросе не сбрасывает диалог к координатору."""
    _post(path, {
        'session_id': SESSION_ID,
        'message': 'Продолжи ровно с места обрыва',
        'lang': 'ru',
    })

    assert FakeAgent.created == ['neural-sync']


@pytest.mark.parametrize('path', ['/stream/', '/json/'])
def test_explicit_client_pin_still_routes_by_keywords(path):
    """Явный slug клиента остаётся приоритетным, а лексика стека — сильнее него."""
    _post(path, {
        'session_id': SESSION_ID,
        'message': 'а как устроено маскирование ПДн?',
        'lang': 'ru',
        'module_slug': 'neural-sync',
    })

    assert FakeAgent.created == ['quantum-shield']
