# План переименования форка: MagesticAI → OpenMagic AI

**Статус:** план (решения по совместимости — точка решения; реализация не начата)
**Дата:** 21.12.2026, ветка контекста `feat/openai-first`
**Логотип:** осознанно отложен — фаза 7, не сейчас

## Что уже сделано

- Рабочая папка перенесена: `C:\Users\IVAN\Documents\Проект по умолчанию\MagesticAI` → **`G:\project\OpenMagic AI`** (robocopy /MOVE, git цел, ветка `feat/openai-first`, HEAD `6bdd50b`).
- ⚠️ В имени папки есть **пробел** — в скриптах/конфигах кавычки обязательны; для GitHub-репозитория пробел лучше не использовать (см. фазу 5).

## Масштаб (замерено 21.12.2026, `git grep -i`)

| Категория | Файлов | Строк | Что это |
|---|---|---|---|
| `MagesticAI` (бренд-текст) | 85 | 407 | README, docs, UI-заголовки, i18n, коммит-сообщения в guide'ах |
| `.magestic-ai` (data-директория) | 169 | 697 | пер-проектные данные: specs/, worktrees/, security-профиль |
| `MAGESTIC_` (env-переменные) | 60 | 224 | 5 переменных (см. ниже) |
| `magestic-ai/` (префикс веток/путей) | 164 | 525 | ветки `magestic-ai/{spec}`, пути в `cli/worktree.py` |
| **Всего `magestic` (any case)** | **372** | **1830** | |

### Env-переменные (переименовывать как группу)

- `MAGESTIC_AI_BACKEND_PATH`, `MAGESTIC_AI_DIR`, `MAGESTIC_AI_MODEL`, `MAGESTIC_AI_TOOLS`, `MAGESTIC_DATA_DIR`
- Единственный источник data-dir: `apps/web-server/server/paths.py:4` — `MAGESTIC_AI_DIR = Path.home() / ".magestic-ai"`

### Пакетные имена

- корневой `package.json`: `"name": "magestic-ai"` (+ поле `bin`)
- `apps/frontend-web/package.json`: `"name": "magesticai-web"`

### Логотип (отложен)

Файлы в `apps/frontend-web/public/`: `favicon.ico`, `favicon-16x16.png`, `favicon-32x32.png`, `logo.png`, `apple-touch-icon.png`.

### Внешние места (вне репозитория)

- GitHub remote: `https://github.com/ivzaislu/MagesticAI.git` (origin, fetch+push)
- WSL-деплой: `/home/ivan/MagesticAI` (рабочая копия), `~/.magestic-ai/.token` (web UI данные)
- Скрипты синка: `C:\Users\IVAN\AppData\Local\Temp\opencode\wsl-sync-fix4.sh` (тянут из старой папки — уже сломались после переноса, чинить отдельно)

## Фазы работ

### Фаза 0 — Решения (подтвердить до старта)

1. **Совместимость data-директории:** при первом запуске новой версии мигрировать `.magestic-ai/` → `.openmagic-ai/` (rename) или поддерживать оба пути с fallback (старый read-only)? Рекомендация: **одноразовый migrate + fallback на чтение** — ничего не потеряем, старые проекты продолжат работать.
2. **Env-переменные:** жёсткое переименование `MAGESTIC_*` → `OPENMAGIC_*`, или двойное чтение (новая приоритетна, старая с deprecation-варнингом)? Рекомендация: **двойное чтение на 1 релиз**, потом удалить старую.
3. **Имя репозитория на GitHub:** `OpenMagicAI` (рекомендация — без пробела, слитно, как бренд) или `openmagic`?
4. **Префикс веток:** `magestic-ai/` → `openmagic/` (рекомендация) — старые локальные ветки с префиксом не мигрировать (их нет сейчас, проверялось).
5. **Ссылки на upstream** (`dataseeek/MagesticAI`) в docs — оставить как есть (атрибуция автора) или пометить «origin upstream»? Рекомендация: оставить, добавить одну строку «This fork: OpenMagic AI».

### Фаза 1 — Бренд-текст (механическая замена, ~1 час)

- `MagesticAI` → `OpenMagic AI`, `MagesticAI` (в коде/именах) → `OpenMagicAI`: README, `guides/`, `docs/`, i18n (`apps/frontend/src/shared/i18n/locales/{en,fr}/*.json`), заголовки UI, промпты (`apps/backend/prompts/*.md`).
- **Осторожно:** не трогать history-ссылки на upstream и license-файлы (AGPL-3.0 сохраняет имя автора).
- Замена case-sensitive по категориям, не глобальный sed по всему.

### Фаза 2 — Data-директория и env (самая чувствительная)

- `paths.py`: `MAGESTIC_AI_DIR` → `OPENMAGIC_AI_DIR`, путь `~/.magestic-ai` → `~/.openmagic-ai` + migrate-логика (фаза 0, решение 1).
- Все 5 env-переменных: определения, чтения, `.env.example`, документация в `guides/` и README.
- Per-project `.magestic-ai/` во всех местах чтения/записи (worktree.py, spec_runner, web-server routes — 169 файлов по замеру, но большая часть — текстовые пути в одном паттерне).
- Тесты: обновить фикстуры, добавиться тест миграции (старый dir → новый dir).

### Фаза 3 — Ветки и worktrees

- `cli/worktree.py`: префикс `magestic-ai/` → `openmagic/`.
- Проверить: активные spec-worktrees у пользователей мигрируются только при следующем билде; старые ветки остаются ( harmless).

### Фаза 4 — Пакетные имена

- корневой `package.json`: `magestic-ai` → `openmagic` (bin-имя CLI тоже — проверить, не ломает ли установленные симлинки).
- `apps/frontend-web/package.json`: `magesticai-web` → `openmagic-web`.
- Python-пакеты: имён пакетов `magestic*` нет (проверено pyproject/setup) — только пути и строки.

### Фаза 5 — GitHub

1. `gh repo rename ivzaislu/OpenMagicAI` (или выбранное имя) — GitHub сам редиректит старый URL, но push/pull продолжат работать только после обновления remote.
2. `git remote set-url origin https://github.com/ivzaislu/OpenMagicAI.git`
3. Если форкаем от upstream `dataseeek/MagesticAI` — связь сохранится автоматически (rename на стороне форка).

### Фаза 6 — WSL-деплой

1. `/home/ivan/MagesticAI` → `/home/ivan/OpenMagicAI` (или `openmagic`): остановить web-server/frontend, mv, обновить пути в `.env`/скриптах, перезапустить.
2. `~/.magestic-ai/` → `~/.openmagic-ai/` (только `.token` — перенести или перегенерить).
3. Перепривязать sync-скрипты на новый Windows-путь `G:\project\OpenMagic AI` (старики уже не работают).
4. В UI-настройках: адрес Strata `http://192.168.0.205:47832` не зависит от переименования — не трогать.

### Фаза 7 — Логотип (ОТЛОЖЕН, по решению владельца)

- Новый логотип OpenMagic AI: генерация/дизайн, замена 5 файлов в `apps/frontend-web/public/` +favicons в `index.html`, цвет/тема при желании.
- Делать **после** фаз 1–6, одним заходом с визуальной проверкой UI.

## Порядок и оценки

| Фаза | Объём | Риск |
|---|---|---|
| 0 Решения | обсуждение | — |
| 1 Бренд-текст | ~1 час | низкий |
| 2 Data-dir + env | ~2–3 часа | **средний** (данные пользователей) |
| 3 Ветки | ~30 мин | низкий |
| 4 Пакеты | ~30 мин | низкий |
| 5 GitHub | 15 мин | низкий (rename + redirect) |
| 6 WSL | ~1 час | низкий (есть резервная копия? — проверить) |
| 7 Логотип | отдельная сессия | — |

**Рекомендуемый заход:** фазы 1+3+4 одним коммитом (механика), фаза 2 отдельным (данные), 5+6 после проверки, 7 — когда захочется.

## Верификация после фаз 1–4

- [ ] `pytest` (backend) — зелёный
- [ ] Frontend: `npm run build` без ошибок, i18n-ключи на месте (en+fr)
- [ ] Web-server стартует, логин legacy-токеном работает
- [ ] `validate_spec.py` проходит
- [ ] grep-контроль: `git grep -i magestic` → только upstream-ссылки и history

## Риски

- **Потеря данных** при migration `.magestic-ai/` → делать migrate идемпотентным и с fallback-чтением (решение №1).
- **Сломанные env** у внешних установок → двойное чтение (решение №2).
- **Пробел в имени папки** `G:\project\OpenMagic AI` — уже живём с ним; в скриптах только кавычки. Для WSL-пути пробел не использовать.
- Переименование GitHub-репо ломает закладки/ссылки в issues-трекере → GitHub редиректит,.accept.

## Открытые вопросы (ответы нужны перед реализацией)

1. Имя репо на GitHub: `OpenMagicAI` / `openmagic` / другое?
2. Migrate data-директории: rename+fallback или поддержка двух путей?
3. Env: двойное чтение на время или сразу жёстко?
4. Когда делать фазы 5–6 (после кода, или параллельно)?