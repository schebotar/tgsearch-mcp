# История изменений

Формат — по мотивам [Keep a Changelog](https://keepachangelog.com/ru/1.1.0/).
Версия пакета берётся из `src/tgsearch_mcp/__init__.py`; тег `vX.Y.Z`
ставится на коммит в `main`.

## 0.5.0 — 2026-12-17

### Добавлено

- `tgsearch-mcp serve` получил транспорт `streamable-http` (по умолчанию
  остаётся `stdio`): флаги `--host`, `--port`, `--path`,
  `--stateless-http`, `--json-response`/`--no-json-response`, `--allowed-host`.
- HTTP-режим: `GET /healthz` (`status`, `version`, `logged_in`), bearer-аутентификация
  по `TGSEARCH_HTTP_TOKEN`/`TGSEARCH_HTTP_TOKEN_FILE` с constant-time проверкой и
  `401`/`WWW-Authenticate`, DNS-rebinding allowlist, лимиты сессий/размера тела,
  rate limit на инструменты и семафор для тяжёлых `tg_index_*`.
- Аудит в stderr JSON-строками: старт/стоп, сессии, `tool_call` с длительностью,
  `ok`, `error_code`, клиентом и `request_id`; секреты, аргументы и тексты
  сообщений не логируются.
- Тесты HTTP-режима: unit (CLI, middleware, лимиты, логи) и интеграционные
  (MCP-клиент по streamable-http, 401, stateless, stdio-регресс, SIGTERM).

### Изменено

- README: раздел про опциональный HTTP-режим и env-таблица HTTP-настроек.

## 0.4.0 — 2026-12-15

### Добавлено

- `tg_index_dialogs` — массовая индексация диалогов с бюджетами
  `per_chat_limit`/`total_limit` и фильтрами по типу/архиву; курсоры каждого
  чата сохраняются, повторный вызов продолжает догрузку.
- `tg_index_status` — офлайн-статус покрытия индекса по чатам: диапазон дат,
  полнота backfill, `partial`/`stale` и сводка.
- `tg_search_index` теперь помечает неполное покрытие: `partial_index: true`
  и `partial_chats`, а пустая выдача подсказывает догрузить историю.
- Индекс хранит два независимых курсора на чат: новые сообщения и
  возобновляемую догрузку старой истории; строки и курсоры коммитятся одной
  транзакцией.

### Изменено

- `tg_index_chat`: параметр `direction` (`auto`/`new`/`older`). История
  догружается через повторные вызовы, а после `FloodWait` продолжение идёт с
  сохранённого курсора без пропусков старых сообщений.

## 0.3.1 — 2026-12-13

### Исправлено

- `tgsearch-mcp setup` больше не считает отозванную сессию рабочей: перед
  показом «Telegram уже подключён» он проверяет её у Telegram. Если ключ
  отозван, сессия удаляется из `config.json`, а страница сразу предлагает новый
  QR-код. Сетевой сбой или `FloodWait` отзывом не считаются — сессия остаётся,
  страница лишь предупреждает, что проверить её не удалось.

## 0.3.0 — 2026-11-26

### Добавлено

- `tg_get_chat_members` — участники группы/супергруппы с `user_id`, именем,
  username и ролью; скрытый список отдаётся как `participants_hidden`, а не
  ошибкой.
- `tg_list_contacts` — контакты аккаунта с фильтром по имени; телефоны только
  при `include_phones=true`.
- `tg_find_chats`: `sort="activity"` и `active_within_days`, а диалоги теперь
  несут `last_message_date` и `last_message_id` — вопрос «какие чаты затихли»
  решается одним вызовом.
- `tg_search_index`: поиск сразу по всем индексированным чатам (`chats`),
  фильтры `min_date`/`max_date`/`sender`/`has_media`/`topic_id`, сортировка
  `relevance`/`date`, режим `mode="any"` (OR) и автоматический OR-fallback
  с пометкой `relaxed`.
- Локальный индекс хранит `reply_to` — «вопросы без ответа» считаются офлайн.

### Изменено

- Инструкции сервера описывают агентские сценарии: вопросы без ответа,
  затихшие чаты, пересечение участников, поиск по нескольким чатам.
- README: разделы про несколько аккаунтов через `TGSEARCH_HOME`, локальный
  характер сервера и новые сценарии; обновлён каталог инструментов.

## 0.2.0 — 2026-11-24

### Добавлено

- `tgsearch-mcp setup` — локальная страница онбординга: получение ключей
  приложения по чеклисту, QR-код картинкой с автообновлением, ввод пароля 2FA
  и готовые конфиги для OpenCode, Codex, Claude Code, Claude Desktop и Cursor.
  Интерфейс на русском и английском (`RU`/`EN` в углу), по умолчанию язык
  берётся из настроек браузера. Слушает только `127.0.0.1`, требует
  одноразовый ключ из терминала, session string в ответы не попадает.
- `errors.py` распознаёт `API_ID_INVALID` и `API_ID_PUBLISHED_FLOOD` и отдаёт
  их как `api_id_invalid` / `api_id_published` с подсказкой.

### Изменено

- README: конфиг OpenCode V2 (`mcp.servers`) вместо старой схемы; добавлены
  готовые конфиги для Codex.
- Явные зависимости `starlette` и `uvicorn` (раньше приходили транзитивно
  с `mcp`, теперь используются напрямую).

## 0.1.0 — 2026-11-23

Первый публичный выпуск.

### Добавлено

- Read-only MCP-сервер для Telegram на своём user-аккаунте (Telethon/MTProto):
  `tg_status`, `tg_find_chats`, `tg_get_chat`, `tg_list_topics`,
  `tg_search_messages`, `tg_search_global`, `tg_get_messages`,
  `tg_index_chat`, `tg_search_index` — всего 9 инструментов.
- Серверный поиск (`messages.search`, `messages.searchGlobal`), поиск по
  форумным топикам, фильтры по типу сообщения, датам и отправителю.
- Необязательный локальный индекс SQLite FTS5: инкрементальная индексация
  чата, офлайн-поиск, обработка `FloodWait` с `retry_after`.
- `tgsearch-mcp login` (QR или телефон + код/2FA), `logout`, `status`,
  `serve`; session string хранится в `config.json` с правами `0600`.
- XDG-пути (`$XDG_CONFIG_HOME`, `$XDG_DATA_HOME`), `TGSEARCH_HOME` и
  `TGSEARCH_INDEX` для изоляции; относительные XDG-значения игнорируются
  по спецификации.
- `scripts/check_api.py` — проверка `api_id`/`api_hash` до логина без отправки
  кода (pre-login QR-токен), с `--save` в `config.json`.
- `scripts/smoke.py` — офлайн-проба сервера по stdio без кредов;
  `scripts/verify.py` — живой find → search → context после логина.

### Инфраструктура

- Упаковка для PyPI (`hatchling`, `tgsearch-mcp` console script,
  `pipx install tgsearch-mcp`), версия из одного места.
- CI: `actionlint`, `gitleaks` по всей истории, pytest на Python 3.10/3.14,
  сборка и `twine check`, установка колеса в чистое окружение,
  `scripts/smoke.py`.
- Релиз по тегу `vX.Y.Z`: проверка «тег на main» и «тег = `__version__`»,
  повторные проверки, публикация на PyPI по OIDC (Trusted Publishing),
  пропуск уже опубликованной версии, GitHub Release.
- `AGENTS.md` — единый источник правил для ИИ-агентов (OpenCode и VS Code
  Copilot читают его нативно); `tests/test_docs.py` сверяет состав инструментов
  с README, `AGENTS.md` и `scripts/verify.py`.
- `SECURITY.md` — как сообщать об уязвимостях и где хранятся секреты.
