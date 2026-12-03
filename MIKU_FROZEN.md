# MIKU заморожен (2026-12-03)

Эта ветка (`archive/miku`, тег `miku-archive-2026-12-03`) — последнее состояние NetSanctum,
в котором MIKU ещё был частью кода: модуль ассистента, агентный рантайм (`app/core/agent*`),
серверный голос (`app/voice`, `docker/voice`) и их compose-сервисы.

В `main` всё это удалено коммитом `b73012a` («Freeze MIKU: take the assistant, agent runtime and
voice out of main»). Клиентская часть (захват голоса и wake-word на ONNX) лежит отдельно,
в репозитории netsanctum-desktop: ветка `archive/miku-voice`, тег `miku-voice-archive-2026-12-03`.

Ниже — то, что всплыло только в процессе удаления. Снаружи MIKU выглядел как отключаемый модуль
(`default_enabled=False`), но на деле в остальную систему проросли связи, которые ни в документации,
ни в архитектуре не были видны как зависимости. Если MIKU когда-нибудь будут возвращать,
это список мест, где он «держит» остальное приложение.

## 1. Напоминания планировщика доставлялись только через MIKU

Самая серьёзная находка. Воркер кладёт напоминания в Redis (`app/core/notifications.py`, ключ
`miku:notify:{user_id}`), а забирал их **только** боковой чат MIKU через
`GET /api/miku/notifications`. Модуль `planner` формально от MIKU не зависел, но без MIKU
напоминания молча копились в Redis и никому не показывались.

В `main` это заменено на ядро: `GET /api/notifications` (`app/core/notifications_router.py`)
и `static/notifications.js`, который подключён в `base.html` на всех страницах и показывает
уведомления всплывашками. Ключ Redis оставлен прежним (`miku:notify:`), чтобы не терять
очередь при обновлении.

**При возврате:** не заводить второй канал доставки — MIKU должен читать тот же core-эндпоинт
или явно делить очередь с ним, иначе два поллера будут отнимать уведомления друг у друга
(чтение очищает очередь).

## 2. Глобальный поиск жёстко привязан к MIKU

`app/modules/search/integrations.py`:

```python
if context.consumer_id != "miku":
    raise IntegrationUnavailableError("Global search is currently scoped to MIKU")
```

`search.global.v1` имеет ровно одного потребителя — MIKU. Без него интеграция существует, индекс
обновляется, но вызвать поиск через реестр некому (реестр отвечает «consumer 'miku' is not
active»). В `main` код поиска не трогали, тесты переписаны так, чтобы проверять сам обработчик,
а не вызов через реестр. Модуль поиска фактически работает вхолостую, пока у него не появится
другой потребитель (UI или другой модуль).

## 3. Брифинг и секция `planner.today.v1`

Контракт `planner.today.v1` потреблялся только брифингом MIKU (`app/modules/miku/briefing.py`).
Тесты планировщика (`app/modules/planner/tests/test_planner_integrations.py`) импортировали
`app.modules.miku.briefing` и модели MIKU (`MikuTask`, `MikuEpisodeMemory`, `MikuCascadeLog`) —
то есть тесты *другого* модуля падали бы при отсутствии MIKU. Класс `PlannerBriefingTests`
в `main` удалён, в остальных тестах таблицы MIKU убраны. Контракт `planner.today.v1` в `main`
остался без потребителя.

## 4. Строгая проверка модулей ломала запуск у существующих установок

`ModuleRegistry.discover` в строгом режиме отказывается стартовать, если в `ENABLED_MODULES`,
`enabled-modules.json` или в маркере установленных модулей есть неизвестный id. Аналогично
`scripts/module_build.py` падал на `--modules ...,miku`. Простое удаление папки модуля превращало
любой `.env` с `miku` в неработающий стек.

В `main` добавлены `RETIRED_MODULE_IDS` (`app/core/modules.py`) и `RETIRED_MODULES`
(`scripts/module_build.py`): такие id тихо отбрасываются с пометкой в логе. `start.sh` к тому же
вычищает `miku` из `NETSANCTUM_MODULES`/`ENABLED_MODULES` при старте.

**При возврате:** убрать `miku` из обоих множеств, иначе модуль будет игнорироваться даже при
наличии кода.

## 5. Таблицы в базе и реестр владения миграциями

Восемь таблиц `miku_*` (`miku_turn_audit`, `miku_profile_memory`, `miku_episode_memory`,
`miku_cascade_log`, `miku_task`, `miku_conversation`, `miku_conversation_message` и др.) остались
в существующих базах — удалять данные без явного решения не стали. Владение ими записано
в `netsanctum_migration_ownership` навсегда, поэтому эти имена нельзя переиспользовать другим
модулем. Миграции MIKU в `main` не выполняются; при возврате они найдут свои таблицы уже на месте
вместе с записью о последней применённой ревизии.

## 6. MIKU проник в ядро и сетевую топологию

Удаление «модуля» на деле затронуло ядро:

- `app/core/config.py` — настройки `AGENT_*` с собственной валидацией;
- `app/main.py` — подключение `agent_router`;
- `app/core/templates/base.html` — подключение ассистента (`miku_enabled`, `miku-assistant.js`)
  на **каждой** странице;
- `tailwind.config.js` — сканировал `static/miku-*.js`, поэтому после удаления пришлось
  пересобирать `static/tailwind.css` (иначе ломается pre-commit проверка CSS);
- `docker-compose.yml` — сервис `web` был подключён к сети `agent-control`, а в `TRUSTED_HOSTS`
  был добавлен хост `web` — только ради того, чтобы `agent-runtime` мог стучаться обратно в веб.
  Это всплыло через падение `tests/test_browser_runtime.py`, который проверял список сетей `web`.
- `docker-compose.gpu.yml`, сети `model-control`, `voice-egress`, `agent-egress`.

## 7. `start.sh` был переплетён с MIKU сильнее всего

Около трети логики скрипта касалось MIKU: генерация секретов `AGENT_RUNTIME_TOKEN` /
`AGENT_INTERNAL_KEY`, флаги `--no-agent`, `--miku-local`, `--miku-module`, `--voice`, профили
compose, проверки каталога голосовых моделей и GGUF-файла, разделы редактора `.env`
(«Assistant providers», «Local model», «Voice»), ротация токенов агента, синхронизация
`FEATURE_MIKU_MODULE` с `NETSANCTUM_MODULES`/`ENABLED_MODULES`, пункты меню Features.
`MIKU_STORAGE_DIR` используется в «Repair storage» как общий путь к `./storage` — оставлен как есть.

Важно: в `main` `docker compose down/up` вызываются с `--remove-orphans`, иначе контейнеры
`agent-runtime`, `miku-llm`, `miku-voice` и т. д. у уже развёрнутых установок остались бы висеть.

## 8. Фоновые циклы без защиты от дублей

Не находка удаления, но связанная с ним: `worker_ready` взводил самоперезапускающиеся циклы
`miku.continue_tasks` и `planner.sweep_reminders` без Celery beat. Защита «взведён ли цикл»
не мешала копиться дублям — на момент заморозки в воркере висело ~120–160 копий цикла
напоминаний, и воркер не мог завершиться (`stop_grace_period: 10m`). Для планировщика это
исправлено в `2dd8db5` (окно прохода `SET NX EX`); в `miku.continue_tasks` в этой ветке такой
защиты **нет** — при возврате её нужно добавить по тому же образцу.

## 9. Названия, которые остались в `main`

- `?miku_item=` в deep-ссылках музыки и видеоархива — используется поиском как обычный
  параметр открытия элемента; переименование ломает существующие ссылки, поэтому оставлен.
- Ключ Redis `miku:notify:` (см. п. 1).
- `app/modules/netsanctum.md` — сгенерированный снимок deepwiki, не правился.

## 10. Клиент (netsanctum-desktop)

- Wake-word на `ort` (onnxruntime) стал причиной отключения macOS-сборок в релизном workflow
  (у `ort-sys` нет бинарника под `x86_64-apple-darwin`). После удаления это ограничение снято,
  но сборки под Mac обратно не включались.
- Разрешение микрофона в WebView (десктоп — WebKitGTK, Android — `RECORD_AUDIO` и
  `onPermissionRequest`) оказалось общим с **голосовыми заметками Vault**. Его оставили:
  удаление вместе с MIKU сломало бы Vault.

## 11. Что не попало в эту ветку

`scripts/agent_bench.py`, `scripts/agent_eval.py`, `scripts/fetch_model.sh` здесь в закоммиченной
версии. На момент заморозки в рабочей копии были незакоммиченные изменения (как минимум права
файлов) — в архив они не вошли.
