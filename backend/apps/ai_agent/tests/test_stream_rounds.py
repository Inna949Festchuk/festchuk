"""
Тесты инструментальных раундов и обрезки ответа в стрим-пути (agent.py).

Инцидент 2026-11-29: «напиши статью на две страницы» — четыре разрешённых
раунда ушли на вызовы инструментов, финальный текст дал фолбэк-раунд с
установкой «краткий ответ» и max_tokens=500, а finish_reason нигде не
читался. Итог: оборванный посреди фразы огрызок, помеченный как полный
ответ, и «статья уже сгенерирована» на следующем ходе.

Сеть и БД не используются: клиент и prepare подменяются фейками, инструмент
в фейковых раундах — несуществующий (его обработчик не трогает БД).
"""
from types import SimpleNamespace

import pytest
from django.core.cache import cache

from apps.ai_agent.services import agent as agent_module
from apps.ai_agent.services.agent import (
    AIAgent,
    FINAL_ROUND_INSTRUCTION,
    LAST_ROUND_HINT,
    PART_MARKER,
    PART_NOTE,
    TRUNCATION_NOTE,
)

SESSION_ID = 'pytest-stream-rounds'
HISTORY_KEY = f'chat_history:{SESSION_ID}'


class FakeSession:
    """Минимум интерфейса сессии (Redis-сессия в тестах не нужна)."""

    def __init__(self):
        self.session_id = SESSION_ID
        self.active_module_slug = ''

    def save(self, update_fields=None):
        pass

    def last_assistant_text(self):
        return ''


class FakeClient:
    """Отдаёт заготовленные раунды чанков и пишет, с чем его вызывали."""

    def __init__(self, rounds):
        self._rounds = list(rounds)
        self.calls = []

    def chat_completion_stream(self, messages, tools=None, **kwargs):
        self.calls.append({'messages': list(messages), 'tools': tools, 'kwargs': kwargs})
        if not self._rounds:
            raise AssertionError('запрошен раунд сверх заготовленных')
        return iter(self._rounds.pop(0))


def _chunk(content=None, tool_calls=None, finish=None, tokens=None):
    delta = SimpleNamespace(content=content, tool_calls=tool_calls or [])
    usage = SimpleNamespace(total_tokens=tokens) if tokens is not None else None
    return SimpleNamespace(
        choices=[SimpleNamespace(delta=delta, finish_reason=finish)], usage=usage
    )


def _tool_call(index, call_id, name, arguments='{}'):
    """Дельта tool-вызова в формате чанков OpenAI-совместимого SDK."""
    return SimpleNamespace(
        index=index, id=call_id, function=SimpleNamespace(name=name, arguments=arguments)
    )


def _text_round(text, finish='stop', tokens=100):
    return [_chunk(content=text, finish=finish, tokens=tokens)]


def _tool_round(name='fake_tool', tokens=100):
    return [
        _chunk(content='Думаю вслух. '),
        _chunk(tool_calls=[_tool_call(0, f'call_{name}', name)], tokens=tokens),
        _chunk(finish='tool_calls'),
    ]


@pytest.fixture(autouse=True)
def no_budget_counters(monkeypatch):
    """Суточные счётчики LLM (Redis) в тестах не трогаем: dev-Redis общий."""
    monkeypatch.setattr(agent_module, 'claim_request', lambda: None)
    monkeypatch.setattr(agent_module, 'record_tokens', lambda n: None)
    cache.delete(HISTORY_KEY)
    yield
    cache.delete(HISTORY_KEY)


@pytest.fixture()
def make_agent(monkeypatch):
    """Фабрика агента с фейковым клиентом и укороченным prepare (без RAG/БД)."""

    class DummyClient:
        def __init__(self, *args, **kwargs):
            pass

    class DummyRag:
        def search_similar(self, *args, **kwargs):
            return []

        def build_context(self, chunks):
            return ''

    monkeypatch.setattr(agent_module, 'RouterAIClient', DummyClient)
    monkeypatch.setattr(agent_module, 'RAGService', DummyRag)

    def factory(rounds, lang='ru'):
        agent = AIAgent(FakeSession(), lang=lang, module_slug='')

        def fake_prepare(user_message):
            return (
                [{'role': 'system', 'content': 'system prompt'}],
                [{'role': 'user', 'content': user_message}],
                '',
                '',
            )

        monkeypatch.setattr(agent, '_prepare', fake_prepare)
        agent.client = FakeClient(rounds)
        return agent

    return factory


def _events(agent, message='напиши статью'):
    return list(agent.process_message_stream(message))


def _done(events):
    matches = [data for event, data in events if event == 'done']
    assert len(matches) == 1, ' стрим обязан закончить ровно одним done'
    return matches[0]


def _history():
    return cache.get(HISTORY_KEY) or []


def test_truncation_flag_when_cut_by_token_limit(make_agent):
    """finish_reason='length' → truncated в done и служебная пометка в истории.

    Пометка — отдельное поле записи: приклеенная к телу она читается моделью
    как часть её собственной реплики и цитируется в продолжении (A9).
    """
    agent = make_agent([_text_round('Фронтенд: киберпанк в', finish='length')])

    done = _done(_events(agent))

    assert done['truncated'] is True
    assert done['text'] == 'Фронтенд: киберпанк в'
    record = _history()[-1]
    assert record['content'] == 'Фронтенд: киберпанк в'
    assert record['note'] == TRUNCATION_NOTE['ru']


def test_no_truncation_marker_when_answer_finished(make_agent):
    """finish_reason='stop' → никакого маркера: целый ответ не должен выглядеть обрезанным."""
    agent = make_agent([_text_round('Полный ответ.')])

    done = _done(_events(agent))

    assert done['truncated'] is False
    record = _history()[-1]
    assert record['content'] == 'Полный ответ.'
    assert 'note' not in record


def test_part_marker_marks_unfinished_part_and_is_stripped(make_agent):
    """Добровольная остановка на части: маркер → truncated, сам маркер срезан.

    По finish_reason такой ответ неотличим от целого ('stop'), поэтому строка
    «Продолжить?» в UI появлялась только при упоре в потолок (лог 2026-11-29
    13:28: finish=stop, truncated=false — и незавершённая статья без предложения
    продолжить).
    """
    agent = make_agent([_text_round(f'Первая часть статьи.\n\n{PART_MARKER["ru"]}')])

    done = _done(_events(agent))

    assert done['truncated'] is True
    assert done['text'] == 'Первая часть статьи.'
    record = _history()[-1]
    assert record['content'] == 'Первая часть статьи.'
    assert record['note'] == PART_NOTE['ru']
    assert PART_MARKER['ru'] not in record['content']


def test_part_marker_of_other_language_also_stripped(make_agent):
    """Оба написания маркера срезаются: после передачи диалога модель может
    зеркалить маркер из общей истории, а не из локали интерфейса."""
    agent = make_agent([_text_round(f'Первая часть.\n\n{PART_MARKER["en"]}')])

    done = _done(_events(agent))

    assert done['truncated'] is True
    assert done['text'] == 'Первая часть.'


def test_marker_like_text_is_not_treated_as_part_marker(make_agent):
    """Не полное совпадение — не маркер: ответ со ссылкой в конце остаётся целым."""
    agent = make_agent([_text_round('Подробности — в [README](/docs/readme/).')])

    done = _done(_events(agent))

    assert done['truncated'] is False
    assert done['text'] == 'Подробности — в [README](/docs/readme/).'


def test_history_note_distinguishes_cut_from_part(make_agent):
    """Пометки разные: обрезанный потолком текст и часть по решению модели —
    модель должна знать, что текст неполный, но не то, что его оборвали."""
    _events(make_agent([_text_round('Часть текста.', finish='length')]))
    cut_note = _history()[-1].get('note')
    _events(make_agent([_text_round(f'Часть текста.\n\n{PART_MARKER["ru"]}')]))
    part_note = _history()[-1].get('note')

    assert cut_note == TRUNCATION_NOTE['ru']
    assert part_note == PART_NOTE['ru']


def test_en_history_marker_follows_ui_language(make_agent):
    """Пометка в истории — на языке интерфейса, иначе модель читает её как текст."""
    agent = make_agent([_text_round('The front end is cut', finish='length')], lang='en')

    _events(agent)

    assert _history()[-1]['note'] == TRUNCATION_NOTE['en']


def test_echoed_part_note_is_stripped_from_answer_and_history(make_agent):
    """A9: модель цитирует пометку из своей прошлой реплики — эхо режется, флаг не трогается.

    Строка в теле ответа не значит, что ответ обрезан: `truncated` ставится
    только по настоящему сигналу (finish=='length' или маркер части), иначе
    противоречие «незаконченный текст с флагом целого» вернётся с другой стороны.
    """
    agent = make_agent([_text_round(f'Вторая часть статьи.\n\n[{PART_NOTE["ru"]}]')])

    done = _done(_events(agent))

    assert done['truncated'] is False
    assert done['text'] == 'Вторая часть статьи.'
    record = _history()[-1]
    assert record['content'] == 'Вторая часть статьи.'
    assert 'note' not in record


def test_note_is_stripped_before_part_marker(make_agent):
    """Порядок реза: пометка стоит ДО маркера части — маркер всё равно находится.

    Обратный порядок (сначала маркер) оставил бы в тексте «...[пометка]»:
    `_split_part_marker` смотрит на самый конец строки.
    """
    agent = make_agent(
        [_text_round(f'Первая часть.\n\n[{PART_NOTE["ru"]}]\n\n{PART_MARKER["ru"]}')]
    )

    done = _done(_events(agent))

    assert done['truncated'] is True
    assert done['text'] == 'Первая часть.'
    record = _history()[-1]
    assert record['content'] == 'Первая часть.'
    assert record['note'] == PART_NOTE['ru']


def test_prose_about_parts_is_not_stripped(make_agent):
    """Срез только по точному совпадению строки: похожая проза остаётся в ответе."""
    answer = 'Это была первая часть плана — продолжения не было по другой причине.'
    agent = make_agent([_text_round(answer)])

    done = _done(_events(agent))

    assert done['text'] == answer
    assert 'note' not in _history()[-1]


def test_model_messages_project_note_as_system_message(make_agent):
    """Поле `note` не уезжает в API ни телом реплики, ни посторонним ключом.

    Иначе (A9) модель читает пометку как собственную фразу и переносит её в
    продолжение; а неизвестное поле сообщения RouterAI отвергает/молча игнорирует.
    """
    agent = make_agent([])
    history = [
        {'role': 'user', 'content': 'напиши статью'},
        {'role': 'assistant', 'content': 'Первая часть.', 'note': PART_NOTE['ru']},
        {'role': 'assistant', 'content': 'Целый ответ.', 'tokens_used': 120},
    ]

    messages = agent._model_messages(history)

    assert messages[1] == {'role': 'assistant', 'content': 'Первая часть.'}
    assert messages[2]['role'] == 'system'
    assert PART_NOTE['ru'] in messages[2]['content']
    assert messages[3] == {'role': 'assistant', 'content': 'Целый ответ.'}
    assert all('note' not in message and 'tokens_used' not in message for message in messages)


def test_legacy_history_note_moved_to_field_on_load(make_agent):
    """Записи старого формата чинятся при загрузке: сессии живут до TTL 4 часа.

    Пока пометка приклеена к телу, модель продолжает цитировать её в
    продолжении, поэтому нормализация обязательна и обязана быть идемпотентной.
    """
    cache.set(
        HISTORY_KEY,
        [
            {'role': 'user', 'content': 'напиши статью'},
            {'role': 'assistant', 'content': f'Первая часть.\n\n[{PART_NOTE["ru"]}]'},
        ],
        60,
    )
    agent = make_agent([])

    history = agent._load_history()

    assert history[-1]['content'] == 'Первая часть.'
    assert history[-1]['note'] == PART_NOTE['ru']
    assert agent._load_history() == history


def test_last_round_hint_only_in_final_tool_round(make_agent):
    """Подсказка «отвечай текстом» — только в результатах последнего раунда."""
    rounds = [_tool_round(f'tool_{i}') for i in range(4)]
    rounds.append(_text_round('Готовый ответ.'))
    agent = make_agent(rounds)

    _events(agent)

    # В calls[i] лежат накопленные результаты раундов 0..i-1.
    tool_messages = {
        call_index: [
            m['content'] for m in call['messages'] if m['role'] == 'tool'
        ]
        for call_index, call in enumerate(agent.client.calls)
    }
    # Раунды 0..2: подсказки быть не должно (иначе модель бросает инструменты
    # слишком рано и не добирает данные).
    for call_index in (1, 2, 3):
        assert tool_messages[call_index], 'раунд обязан вернуть результат инструмента'
        for content in tool_messages[call_index]:
            assert LAST_ROUND_HINT['ru'] not in content
    # Раунд 3 (max_tool_rounds): следующий ход — финальный, подсказка обязана
    # стоять именно у его результатов, ровно один раз на весь диалог хода.
    with_hint = [c for c in tool_messages[4] if LAST_ROUND_HINT['ru'] in c]
    assert len(with_hint) == 1
    assert LAST_ROUND_HINT['ru'] in tool_messages[4][-1]


def test_fallback_round_has_no_shrunk_ceiling_or_brief_instruction(make_agent):
    """Фолбэк-раунд: полная установка на развёрнутый ответ и штатный потолок токенов."""
    rounds = [_tool_round(f'tool_{i}') for i in range(4)]
    rounds.append(_text_round('Ответ после исчерпания раундов.'))
    agent = make_agent(rounds)

    _events(agent)

    fallback = agent.client.calls[4]
    assert fallback['messages'][-1]['content'] == FINAL_ROUND_INSTRUCTION['ru']
    assert 'кратк' not in fallback['messages'][-1]['content'].lower()
    assert 'max_tokens' not in fallback['kwargs']


def test_long_form_rules_carry_real_token_ceiling(settings):
    """Правило длинного текста обязано называть актуальный потолок из env."""
    settings.ROUTERAI_LLM_MAX_TOKENS = 1234

    rules = agent_module._long_form_rules('ru')

    assert '1234' in rules
    assert str(int(1234 * 2.5)) in rules
    assert TRUNCATION_NOTE['ru'] in rules


def test_tool_round_text_kept_in_done_and_history(make_agent):
    """Текст tool-раундов остаётся в ответе: раньше его затирал следующий раунд."""
    agent = make_agent([
        [
            _chunk(content='Первая часть. '),
            _chunk(tool_calls=[_tool_call(0, 'call_1', 'fake_tool')], tokens=90),
            _chunk(finish='tool_calls'),
        ],
        _text_round('вторая часть.', tokens=110),
    ])

    events = _events(agent)
    done = _done(events)

    assert done['text'] == 'Первая часть. вторая часть.'
    assert done['tokens_used'] == 200
    deltas = ''.join(data['text'] for event, data in events if event == 'delta')
    assert deltas == done['text']
    assert _history()[-1]['content'] == done['text']


def test_sync_path_marks_truncated_answer(make_agent, monkeypatch):
    """JSON-путь (не стрим) читает finish_reason так же: пометка в истории обязана быть."""

    def _response(content, finish):
        message = SimpleNamespace(content=content, tool_calls=[])
        choice = SimpleNamespace(message=message, finish_reason=finish)
        return SimpleNamespace(
            choices=[choice],
            usage=SimpleNamespace(total_tokens=1000, prompt_tokens=800),
        )

    agent = make_agent([])
    monkeypatch.setattr(
        agent.client, 'chat_completion_with_tools',
        lambda **kwargs: _response('Фронтенд: киберпанк в', 'length'),
        raising=False,
    )

    text, tokens = agent.process_message('напиши статью')

    assert text == 'Фронтенд: киберпанк в'
    assert tokens == 1000
    record = _history()[-1]
    assert record['content'] == 'Фронтенд: киберпанк в'
    assert record['note'] == TRUNCATION_NOTE['ru']


def test_sync_path_strips_part_marker(make_agent, monkeypatch):
    """JSON-путь знает про маркер части: он не должен попадать ни в ответ, ни в историю."""

    def _response(content, finish):
        message = SimpleNamespace(content=content, tool_calls=[])
        choice = SimpleNamespace(message=message, finish_reason=finish)
        return SimpleNamespace(
            choices=[choice],
            usage=SimpleNamespace(total_tokens=400, prompt_tokens=300),
        )

    agent = make_agent([])
    monkeypatch.setattr(
        agent.client, 'chat_completion_with_tools',
        lambda **kwargs: _response(f'Первая часть.\n\n{PART_MARKER["ru"]}', 'stop'),
        raising=False,
    )

    text, _tokens = agent.process_message('напиши статью')
    record = _history()[-1]

    assert text == 'Первая часть.'
    assert record['content'] == 'Первая часть.'
    assert record['note'] == PART_NOTE['ru']
    assert PART_MARKER['ru'] not in record['content']


def test_long_form_rules_teach_the_part_marker(settings):
    """Правило обязано называть ровно тот маркер, который срезает бэкенд, и
    запрещать его у целого ответа — иначе сговор промпта и партера разъедется."""
    settings.ROUTERAI_LLM_MAX_TOKENS = 500

    for lang in ('ru', 'en'):
        rules = agent_module._long_form_rules(lang)
        assert PART_MARKER[lang] in rules
        assert PART_NOTE[lang] in rules


def test_compactness_rules_sized_from_ceiling(settings):
    """Правило компакжности берёт числа из env: потолок урезали вдвое — цифры в
    промпте обязаны за ним последовать, а не остаться старыми."""
    settings.ROUTERAI_LLM_MAX_TOKENS = 500

    rules = agent_module._compactness_rules('ru')

    assert '500' in rules
    assert str(int(500 * 2.5)) in rules
    assert str(int(500 * 2.5) // 2) in rules
    assert '1000' not in rules
