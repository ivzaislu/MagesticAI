# План доработки: полный цикл Issue → задача → PR → одобрение → ответ

**Статус:** план (решения подтверждены 21.12.2026; реализация не начата)
**Дата:** 21.12.2026, ветка контекста `feat/openai-first`
**Владелец:** ivzaislu

## Цель

Один непрерывный флоу:

```
Issue на GitHub
  → импорт как задача            (ЕСТЬ)
  → сборка Planner→Coder→QA      (ЕСТЬ)
  → кнопка Ship (одобрение)      (НЕТ — нового действия)
       ├─ PR: push + gh pr create, если ещё нет  (ЕСТЬ, переиспользуем)
       ├─ ответ в issue: LLM-сводка + ссылка на PR (НЕТ — add_comment есть, не используется)
       └─ close issue            (ЕСТЬ, но срабатывает рано — на done, без ответа)
  → merge PR в main              (ВРУЧНУЮ на GitHub — авто-merge НЕ делаем)
```

## Что уже есть (проверено по коду)

| Что | Где | Нюанс |
|---|---|---|
| Импорт issue как задачи | `apps/web-server/server/routes/github.py:1158` | Создаёт spec `042-gh7-slug`, сохраняет `githubIssue.number` в `requirements.json`; есть автосинк в настройках (`GitHubIntegration.tsx`) |
| Создание PR из задачи | `tasks.py:3022 create_pr_from_task` | rebase → `git push -u origin` → `gh pr create`; поддерживает draft и cross-fork |
| AI-ревью PR | `services/pr_review_service.py` + `runners/github/orchestrator.review_pr()` | Постит findings прямо в GitHub; ревью фоллоу-апов есть |
| Авто-close issue | `tasks.py:1144 _try_close_github_issue` | Вызывается при статусе задачи → `done` (`tasks.py:1229`). **Только close, без ответа** |
| Примитивы GitHub | `runners/github/providers/github_provider.py` | `add_comment`, `close_issue`, `merge_pr`, `post_review`, labels — всё через `gh` CLI |
| Автофикс по label | `runners/github/services/autofix_processor.py` | **Заглушка**: проверяет права, ставит статус `CREATING_SPEC` и останавливается (строка ~134) |

## Пробелы

1. **Нет ответа в issue.** `add_comment` существует, но веб-флоу его не вызывает — issue закрывается молча.
2. **Close срабатывает рано.** На `done` (завершение сборки), а не после одобрения/merge — и без объяснения.
3. **PR не связан с issue.** В тело PR не подставляется `Fixes #N` — трассируемость теряется (закрытие случится на ship, но связь PR↔issue не видна).
4. **Нет единого действия «одобрить».** PR создаётся отдельно, ответ в issue отсутствует, close привязан к `done`.
5. **Автофикс по label не доведён** (заглушка) — отложен до отдельной сессии (решение №4).

## Фазы работ

### Фаза 1 — Связка PR ↔ issue (малая, ~30 строк)

- В `create_pr_from_task` в тело PR добавлять `Fixes #N`, если у задачи есть `metadata.githubIssueNumber` или `githubIssue.number`.
- Закрытие всё равно произойдёт на ship (фаза 2), но связь PR↔issue станет видимой на GitHub и сработает как страховка при ручном merge.
- Файлы: `apps/web-server/server/routes/tasks.py` (сборка `pr_body`), тест.

### Фаза 2 — Действие «Ship» (одобрение)

- Новый endpoint `POST /api/tasks/{task_id}/ship`:
  1. Проверка: QA подписан (`qa_signoff.status == "approved"`).
  2. Если PR ещё нет → создать (переиспользовать `create_pr_from_task`: push + `gh pr create`).
  3. Ответ в issue (фаза 3).
  4. Close issue (перенести `_try_close_github_issue` сюда; с `done` убрать).
  5. **PR остаётся открытым** — merge в main пользователь делает вручную на GitHub (решение №1).
- Идемпотентность: повторный ship существующей задачи не создаёт дублей PR/комментариев (проверять по сохранённому `prNumber` в metadata).
- UI: кнопка «Ship» на карточке задачи + confirm-диалог (i18n ключи во все локали по правилам AGENTS.md).
- Файлы: `tasks.py`, `TaskCard.tsx`, `locales/{en,fr}/*.json`.

### Фаза 3 — LLM-ответ в issue

- Генерация комментария: что сделано (сводка коммитов/подзадач из `implementation_plan.json` + `qa_report.md`) + ссылка на PR + статус («PR открыт, ждёт merge — автор одобрил»).
- Через фабрику провайдеров (`providers/factory.py`) — работает на Strata, Claude не нужен (после `6bdd50b`).
- Отправка: `run_gh_command(["issue", "comment", str(N), "--body", ...])` или `github_provider.add_comment`.
- Fallback: если LLM недоступен — шаблонный текст («Fixed in PR #N»).
- Файлы: новый небольшой сервис в `web-server/server/services/` (по образцу `pr_review_service.py`).

### Фаза 4 — Автофикс по label (ОТЛОЖЕНА до отдельной сессии, решение №4)

- Доработать заглушку `AutoFixProcessor.process_issue()`: label-триггер → автосоздание спеки → сборка → тот же ship-флоу после одобрения.
- Проверки прав (`permission_checker`) уже есть.
- Сейчас ручной импорт issue достаточен; вернуться, когда захочется полностью автономный цикл.

## Предусловия (проверить до старта)

- [ ] `gh auth status` в WSL — залогинен ли `gh` (всё идёт через gh CLI)
- [ ] Push + merge права в целевой репозиторий
- [ ] `gh` установлен в WSL-окружении, где работает web-server

## Принятые решения (21.12.2026)

1. **Merge после одобрения:** НЕ автоматический. Ship пушит/создаёт PR и отвечает в issue; merge в main — вручную на GitHub. PR остаётся открытым.
2. **Close issue:** после ship — сначала LLM-ответ, потом close.
3. **Одобрение:** новая кнопка «Ship» в UI (не переиспользуем done/канбан).
4. **Фаза 4** (автофикс по label): отложена, отдельная сессия позже.

## Риски

- `gh` не залогинен на сервере → весь флоу молча падает; проверять сначала (`gh auth status` в WSL).
- rebase/force-push в общую ветку — только `--force-with-lease` (уже так).
- Ответ в issue от малой модели может быть мусорным → обязателен шаблонный fallback.
- **Issue закрывается до merge PR** (осознанный выбор): если PR не смержат — issue останется закрытым. Компромисс: в ответе указывать статус PR («открыт, ждёт merge»), чтобы было видно, что фикс ещё не в main.
- Двойное закрытие (`Fixes #N` + явный close) — harmless, GitHub игнорирует повторный close.

## Оценка

Фазы 1–3: небольшие правки (~150–300 строк с тестами), 1 сессия.
Фаза 4: средняя, отдельная сессия.
