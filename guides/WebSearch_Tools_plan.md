# План доработки: веб-поиск агентов (WebSearch + WebFetch) для OpenAI-пути

**Статус:** план (проверки сделаны 21.12.2026; реализация не начата)
**Дата:** 21.12.2026, ветка контекста `feat/openai-first`
**Связанный план:** `Issue_to_PR_Ship_plan.md` (обе доработки независимы)

## Кто за что отвечает (ответ на вопрос «планировщик или поисковик?»)

- **Планировщик (planner) НЕ ищет в интернете.** Он строит `implementation_plan.json` из `spec.md` + `research.json`.
- **Ищет Researcher** — фаза `research` spec-пайплайна (`spec/phases/requirements_phases.py:183 phase_research`, промпт `prompts/spec_researcher.md`). Для standard/complex задач; simple задачи пропускают её (минимальный `research.json`). Валидирует внешние зависимости: имена пакетов, API-паттерны, gotchas → пишет `research.json`.
- Рядом ещё два потребителя поиска: `roadmap/competitor_analyzer.py` («Use WebSearch to find competitors») и discovery-фаза.

## Что уже есть (проверено по коду)

| Что | Где | Нюанс |
|---|---|---|
| Веб-инструменты на Claude-пути | `agents/tools_pkg/models.py:28` — `WEB_TOOLS = ["WebFetch", "WebSearch"]`, «always available to all agents»; `core/client.py:709` — `WebSearch(*)` в allow list | Это **built-in tools claude-agent-sdk**. На Claude-пути поиск есть. |
| Валидация аргументов | `security/tool_input_validator.py:19-20` — правила для `WebFetch: [url]`, `WebSearch: [query]` | Система была **спроектирована** под эти инструменты, но для OpenAI-пути не реализована |
| Агентный цикл + tool calling | `providers/openai_compatible_agentic.py` + `tools/definitions.py` + `tools/executor.py` | Работает на Strata: **проверено 21.12.2026** — Strata вернула `finish_reason: "tool_calls"` с корректным `search_web` вызовом |
| Инструменты OpenAI-пути | `tools/definitions.py` — только Read, Write, Edit, Bash, Glob, Grep | **Веб-инструментов нет.** Researcher на Strata валидирует зависимости по памяти модели, а не из интернета |

## Пробел

На Strata-пути (дефолт форка) **ни один агент не имеет доступа к интернету**: research-фаза «валидирует» пакеты по знаниям модели (могли устареть), competitor_analyzer ссылается на несуществующий инструмент. Нужны два инструмента в агентный тулсет.

## План работ (маленький, ~150–250 строк)

### 1. Определения инструментов — `tools/definitions.py`

- `WebSearch`: параметры `{query: string}` — поиск, возвращает top-N результатов (title, url, snippet).
- `WebFetch`: параметры `{url: string}` — загрузка страницы, возвращает извлечённый текст.
- Схемы в формате OpenAI function calling (уже есть обвязка в `get_tool_definitions`).

### 2. Исполнители — `tools/executor.py` (в `_handlers`)

- **WebSearch**: DuckDuckGo **без API-ключа** (библиотека `ddgs`) как дефолт; опционально SearXNG (свой URL в конфиге) и Tavily/Serper (если есть ключ). Top 5–10 результатов.
- **WebFetch**: HTTP GET (timeout 15–30 с, лимит ~1 МБ) → HTML→text (простой экстрактор или `readability-lxml`); markdown/JSON/text — как есть.
- Оба: graceful error при недоступности (агент продолжает, фаза не падает).

### 3. Безопасность

- Подключить к `tool_input_validator` (заглушка уже есть).
- **WebFetch deny-list**: `localhost`, приватные диапазоны (`127.*`, `10.*`, `192.168.*`, `172.16-31.*`, `169.254.*`), `file://`, metadata-эндпоинты; только http/https.
- **WebSearch**: лимит длины query, экранирование.

### 4. Раздача инструментов агенту

- Добавить `WebSearch`/`WebFetch` в дефолтный тулсет `OpenAICompatibleAgenticProvider` для фаз research/discovery/roadmap (по аналогии с Claude-путём: «always available»).
- Обновить промпт `prompts/spec_researcher.md`: явно указать инструменты и формат `research.json`.

### 5. Зависимости

- `ddgs` (или `duckduckgo-search`) в requirements — чистый Python, без ключей.
- Опционально `readability-lxml` для извлечения текста.

## Предусловия (чек-лист)

- [x] Strata поддерживает tool calling — **проверено 21.12.2026** (тест-запрос вернул `tool_calls`)
- [ ] `ddgs` установлен в WSL venv (после реализации)
- [ ] (опционально) SearXNG поднят, если захотите свой поисковик без внешних зависимостей

## Риски

- DuckDuckGo без ключа может троттлить/банить при частых запросах → кэш результатов + лимит вызовов на сессию.
- WebFetch на JS-тяжёлых страницах вернет мало текста → accept (для валидации API-паттернов обычно достаточно docs-страниц).
- Модель может зациклиться на поиске → лимит итераций тул-лупа уже есть (`_DEFAULT_MAX_TURNS = 25`).

## Оценка

Одна сессия, ~150–250 строк + тесты. Независимо от ship-плана.
