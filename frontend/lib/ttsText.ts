// Постобработка текста, уходящего в TTS (чистые функции, без React/DOM —
// модуль тестируется в node). Синтезатор (Gemini) выбирает язык по
// плотности английского в куске: насыщенные терминами фразы он читает
// по-английски, даже если они начинаются с кириллицы. Поэтому снижаем
// плотность английского и заменяем английские связки:
//   1. убираем английские скобки-глоссы («Nginx (reverse proxy, rate
//      limiting, static/media)» → «Nginx») — текст на экране не меняется;
//   2. известные английские связки заменяем русскими эквивалентами.
// Перенос лейблов («Label — описание» → «описание — это Label») удалён:
// он ломал грамматику в середине фразы («усилен pgvector» → «усилен Я
// перевожу… — это pgvector») и склеивал буллеты в монстр-предложение
// (инцидент 2026-11-20). Промт-правила (agent.py) сами снижают английские
// начала предложений.
// en=true (англоязычный UI) — pass-through: продукт русскоязычный.

// Фразы целиком, по \b, регистронезависимо; редкие в русской речи.
const ENGLISH_CONNECTIVES: Array<[RegExp, string]> = [
  [/\bas mentioned above\b/gi, 'как уже говорилось'],
  [/\bin summary\b/gi, 'в общем итоге'],
  [/\bin conclusion\b/gi, 'в итоге'],
  [/\bfor example\b/gi, 'например'],
  [/\bfor instance\b/gi, 'к примеру'],
  [/\bin particular\b/gi, 'в частности'],
  [/\bin addition\b/gi, 'кроме того'],
  [/\bfurthermore\b/gi, 'кроме того'],
  [/\bmoreover\b/gi, 'ещё'],
  [/\blet me explain\b/gi, 'поясню'],
  [/\bnote that\b/gi, 'обрати внимание'],
];

const applyConnectives = (s: string): string =>
  ENGLISH_CONNECTIVES.reduce((acc, [re, ru]) => acc.replace(re, ru), s);

// Доля кирилличных букв в латинице+кириллице строки (0..1).
const cyrillicShare = (s: string): number => {
  const letters = s.match(/[A-Za-zА-Яа-я]/g);
  if (!letters || letters.length < 4) return 0;
  return letters.filter((c) => /[А-Яа-я]/.test(c)).length / letters.length;
};

// Убираем скобки-глоссы, которые почти целиком английские — они главный
// источник плотности английского («(reverse proxy, rate limiting,
// static/media)»). Короткие теги (≤6 символов: «(DB0)», «(RAG)»,
// «(RU/EN)») и русские глоссы («(векторные представления)») оставляем.
// Скобки простые, без вложенности — глоссы в ответах именно такие.
const stripEnglishGlosses = (text: string): string => {
  let out = text.replace(/\(([^()]*)\)/g, (whole, inner: string) => {
    const content = inner.trim();
    if (content.length <= 6) return whole;
    return cyrillicShare(content) < 0.3 ? ' ' : whole;
  });
  // Осиротевшие скобки на границах чанка: кусок мог разрезаться посреди
  // глоссы — хвостовая незакрытая «(…» и ведущая «…)» (её начало в
  // предыдущем чанке). Тоже английские, убираем.
  out = out.replace(/\([^()]*$/, ' ');
  out = out.replace(/^[^()]*\)/, ' ');
  // Артефакты пунктуации после удаления: «Nginx , gunicorn» → «Nginx, gunicorn».
  out = out.replace(/\s+([,;:.])/g, '$1');
  out = out.replace(/^[,;:.]\s*/, '');
  out = out.replace(/\s{2,}/g, ' ');
  return out.trim();
};

export function normalizeTtsLanguage(text: string, en = false): string {
  if (en || !text) return text;
  return applyConnectives(stripEnglishGlosses(text));
}

// Служебный маркер «часть не закончена» — парный к PART_MARKER в agent.py.
// Модель ставит его последней строкой, когда остановилась на первой части
// длинного ответа: по нему интерфейс предлагает «Продолжить». В тексте ответа
// и в озвучке маркера быть не должно: бэкенд срезает его из `done.text` и из
// истории, а здесь — хвост при стриме (до бэкенда он ещё не дошёл) и куски,
// уходящие в синтез.
export const PART_MARKERS = ['[ПРОДОЛЖИТЬ]', '[CONTINUE]'];

// Срезаем маркер с конца строки. Проверяем и его префиксы: при стриме приходит
// только начало маркера («[ПРО»), и показывать его нельзя. Ложных срабатываний
// нет: любой префикс начинается с «[», а markdown-ссылка («[текст](url)»)
// квадратной скобкой не оканчивается. Кратковременная потеря ведущей «[» у
// ещё не дописанной ссылки — косметика, `done` заменяет текст целиком.
export function stripPartMarker(text: string): string {
  if (!text) return text;
  for (const marker of PART_MARKERS) {
    for (let n = marker.length; n >= 1; n -= 1) {
      const prefix = marker.slice(0, n);
      if (text.endsWith(prefix)) {
        return text.slice(0, text.length - prefix.length).replace(/\s+$/, '');
      }
    }
  }
  return text;
}

// Полный маркер в любом месте куска: чанкер режет по концам предложений, и
// маркер может оказаться целым куском или его серединой — голос читать его не
// должен. Точное совпадение, без эвристики по словам.
export function removePartMarkers(text: string): string {
  if (!text) return text;
  return PART_MARKERS.reduce((acc, marker) => acc.split(marker).join(' '), text);
}

// Служебные пометки истории (PART_NOTE / TRUNCATION_NOTE в agent.py). С 2026-11-29
// они живут отдельным полем записи и приходят модели отдельным system-сообщением,
// но история в Redis живёт до TTL и старые записи держат пометку приклеенной к
// тексту реплики — модель переносит эту строку в продолжение дословно (расхождение
// A9). Бэкенд режет эхо из `done` и из истории, но `delta` уходят раньше: экран и
// озвучку чиним здесь. Литералы без скобок — в истории пометка встречалась и голой,
// и в квадратных скобках, и цитируется моделью тоже по-разному.
export const SERVICE_NOTES = [
  'это была первая часть — материал не закончен, продолжения не было',
  'this was the first part — the material is not finished, it was never continued',
  'ответ обрезан лимитом токенов — продолжения не было',
  'the answer was cut off by the token limit — it was never continued',
];

// Хвостовой префикс пометки режем только достаточно длинный: префиксы — обычная
// русская фраза («это была первая часть»), и короткий хвост резать опасно, можно
// съесть конец законного ответа.
const SERVICE_NOTE_MIN_PREFIX = 20;

export function stripServiceNotes(text: string): string {
  if (!text) return text;
  // Полный литерал в любом месте: голый (новое поле note) и в скобках (то, что
  // показывала старая история и что модель копирует с скобками).
  let out = text;
  for (const note of SERVICE_NOTES) {
    out = out.split(`[${note}]`).join(' ').split(note).join(' ');
  }
  // Срез пометки обязан убрать и её пустую строку: иначе маркер части, стоявший
  // ПЕРЕД пометкой («...[ПРОДОЛЖИТЬ]\n\n[пометка]»), перестаёт быть хвостовым и
  // stripPartMarker его не найдёт — строка мелькнет на экране до `done`.
  if (out !== text) out = out.replace(/\s+$/, '');
  // Хвост: при стриме пометка приходит посимвольно и до реза бэкендом её начало
  // уже видно на экране и уже может уйти в синтез. Оставшуюся ведущую «[» снимает
  // stripPartMarker — поэтому порядок вызовов: сначала этот стриппер, затем он.
  const tail = out.replace(/\s+$/, '');
  for (const note of SERVICE_NOTES) {
    for (let n = Math.min(note.length, tail.length); n >= SERVICE_NOTE_MIN_PREFIX; n -= 1) {
      if (tail.endsWith(note.slice(0, n))) {
        return tail.slice(0, tail.length - n).replace(/\s+$/, '');
      }
    }
  }
  return out;
}

// Идентификаторы с подчёркиваниями синтезатор читает слитно: markdown-стриппер
// снимает «_» как курсив, и «search_fires» звучит как «searchfires» (замер
// 2026-11-28). Разбиваем такие токены пробелами, чтобы голос произнёс части
// отдельно. Дефис трогаем только внутри токена с подчёркиванием
// («GeoAi-agent_fire_space»): в обычной речи дефис произносится корректно, а
// «по-русски»/«FastAPI-based» разбивание сломало бы.
export function spellIdentifiers(text: string): string {
  if (!text || !text.includes('_')) return text;
  return text.replace(/[A-Za-z0-9]+(?:[-_]+[A-Za-z0-9]+)+/g, (token) =>
    token.includes('_') ? token.replace(/[-_]+/g, ' ') : token,
  );
}

// Плотность латиницы в окне текста. Синтезатор выбирает язык на уровне всего
// запроса-куска: латинский пробег («FastMCP», «search_fires», «JSON-схемы»)
// переводит в английский ВЕСЬ кусок, включая идущую после него кириллицу
// (замер 2026-11-27: кусок 396 зн при 28% латиницы читался по-английски).
// Чанкер режет кусок по координатам этого пробега, чтобы плотная латиница
// ушла в отдельный короткий запрос, а русские куски остались русскими.
const DENSE_WINDOW = 150;
const DENSE_MIN_CYRILLIC = 0.62;

// Служебные окна без букв (код-фенс, таблица, «(DB0)») плотными не считаем.
const windowCyrillic = (s: string): number => {
  const letters = s.match(/[A-Za-zА-Яа-я]/g);
  if (!letters || letters.length < 8) return 1;
  return letters.filter((c) => /[А-Яа-я]/.test(c)).length / letters.length;
};

// Координаты первого плотного латинского пробега (окно 150 зн, шаг 20) или
// null, если текст в основном кириллический.
export function findDenseLatinSpan(text: string): { start: number; end: number } | null {
  if (!text) return null;
  let start = -1;
  for (let i = 0; i + 40 <= text.length; i += 20) {
    if (windowCyrillic(text.slice(i, i + DENSE_WINDOW)) < DENSE_MIN_CYRILLIC) {
      start = i;
      break;
    }
  }
  if (start < 0) return null;
  let end = Math.min(start + DENSE_WINDOW, text.length);
  for (let i = start + 20; i + 40 <= text.length; i += 20) {
    if (windowCyrillic(text.slice(i, i + DENSE_WINDOW)) >= DENSE_MIN_CYRILLIC) break;
    end = Math.min(i + DENSE_WINDOW, text.length);
  }
  return { start, end };
}
