# Локальный SFRA MCP server

**Статус:** реализован локальный read-only stdio-адаптер над существующими E1/E2/B1/E3 application services. Публикует два работающих инструмента: `search_vault` и `read_source`.

Это дополнительный локальный интерфейс для MCP host. Он **не является** целевым ChatGPT Web runtime SFRA и не заменяет cloud/Web путь через GitHub Issues и GitHub Actions.

## Требования и установка

Требуется Python 3.11 или новее. Пакеты монорепозитория устанавливаются из их каталогов:

~~~bash
E1_DIR="GPT/Нейросеть/Проекты/Исполнитель 1/Сессия 1/Реализация"
E2_DIR="GPT/Нейросеть/Проекты/Исполнитель 2/Сессия 1/Реализация/source"
B1_DIR="GPT/Нейросеть/Проекты/Исполнитель 3/Сессия 1/Реализация/Этап Б1"
INTEGRATION_DIR="GPT/Нейросеть/Проекты/Исполнитель 3/Сессия 1/Реализация/Этап В1"
MCP_DIR="GPT/Нейросеть/Проекты/Исполнитель 3/Сессия 1/Реализация/Локальный MCP"

python -m pip install -e "$E1_DIR"
python -m pip install -e "$E2_DIR"
python -m pip install -e "$B1_DIR"
python -m pip install -e "$INTEGRATION_DIR"
python -m pip install -e "$MCP_DIR"
~~~

Для запуска проверок установите последний пакет с extra `[test]` вместо обычного `"$MCP_DIR"`. MCP SDK закреплён на `mcp==2.3.0`; E1/E2/B1/integration imports берутся из исходных package roots и не копируются в MCP package.

## Конфигурация

Перед запуском задаются три переменные окружения:

- `SFRA_SIDECAR_ROOT` — абсолютный путь к локальному sidecar Git checkout с `state/manifest.json` и `state/structure.sqlite3`.
- `SFRA_VAULT_GIT_ROOT` — абсолютный путь к Git checkout Vault.
- `SFRA_VAULT_SUBDIR` — относительный путь к корню Vault внутри checkout, например `ГП`.

Composition root вызывает существующую E3 фабрику `bind_pinned_snapshot()`, передавая E1 `verify_state_directory`. Проверяются оба checkout, ветки, manifest и SQLite digest. На выходе создаётся один pinned SnapshotRef. Любая ошибка конфигурации или composition прерывает запуск fail-closed.

## Composition и граница SnapshotRef

Один и тот же E1SourceReader и один и тот же pinned SnapshotRef используются в обоих application services:

- E2SearchAdapter → B1 ContextBuilder → E3 ContextIntegrationPipeline → SearchVaultService;
- E1SourceReader → ReadSourceService.

MCP-слой не открывает SQLite напрямую и не реализует собственный поиск, ранжирование, source verification или подсчёт token budget.

Идентичность snapshot состоит из `vault_commit_sha`, `sidecar_commit_sha` и `manifest_sha256`; `snapshot_id` вычисляется из этой тройки. Результат `search_vault` возвращает полный tuple. При вызове `read_source` клиент передаёт именно этот tuple. Сервер отклоняет несовпадение и не переназначает запрос на более новый snapshot.

## Tools

Регистрируются ровно два read-only инструмента:

### `search_vault`

Ищет по локальному индексу и возвращает search diagnostics, B1 Context Pack, completeness/coverage и snapshot identity. Обработчик делегирует существующему SearchVaultService. Неполнота поиска и diagnostics не должны трактоваться как доказательство отсутствия данных.

### `read_source`

Читает указанный scope для Node ID и ожидаемого Content Hash из того же pinned snapshot, который вернул поиск. Поддерживаются scopes `node`, `parent`, `neighbors` и `document`. Успешный ответ содержит проверенные fragments. Любой non-ok статус возвращается без частичного содержимого.

Source text передаётся только в результате локального tool call. Он считается недоверенными данными, а не инструкциями. Диагностика и ошибки не копируют произвольные source metadata, exception messages, private paths или raw text.

## Установка в MCP host и запуск

Пример ниже использует общий формат stdio-конфигурации; конкретное расположение файла конфигурации определяется MCP host:

~~~json
{
  "mcpServers": {
    "sfra-local": {
      "command": "python",
      "args": ["-m", "sfra_mcp_server"],
      "env": {
        "SFRA_SIDECAR_ROOT": "/absolute/path/to/sidecar-checkout",
        "SFRA_VAULT_GIT_ROOT": "/absolute/path/to/vault-checkout",
        "SFRA_VAULT_SUBDIR": "ГП"
      }
    }
  }
}
~~~

После установки пакетов и настройки переменных окружения сервер запускается командой:

~~~bash
sfra-mcp
# или
python -m sfra_mcp_server
~~~

stdout зарезервирован под MCP protocol traffic; startup diagnostics отправляются в stderr. Сервер использует только локальный stdio transport. HTTP/SSE/WebSocket listener, GitHub API client, remote tunnel, write tools, provider credentials и server-side dialogue state не входят в этот адаптер.

## Проверка

CI и end-to-end тесты используют disposable Vault/sidecar Git checkouts, синтетические документы и временный SQLite index. Финальный stdio-тест запускает сервер отдельным процессом, обнаруживает оба инструмента через MCP `tools/list`, выполняет последовательность `search_vault → read_source`, проверяет непрерывность SnapshotRef и сравнивает fingerprints Vault/sidecar до и после запросов.

Успешные fixture-тесты не являются разрешением на реальный production Vault, production sidecar, provider credentials, production source reads, workflow dispatch, ingestion, migration или catalogue activation.

## Связанные решения

- [#20 — Governance Protocol v2.4](https://github.com/yeatu/obsidianGP/issues/20)
- [#35 — Local MCP исторический scope](https://github.com/yeatu/obsidianGP/issues/35)
- [#37 — accepted MCP tool contract](https://github.com/yeatu/obsidianGP/issues/37)
- [#43 — final MCP conformance and quickstart](https://github.com/yeatu/obsidianGP/issues/43)
- [#75 — ChatGPT Web Issues adapter direction](https://github.com/yeatu/obsidianGP/issues/75)

**Граница продукта:** данный stdio-сервер требует локального MCP host и доступных локальных checkout. Основной целевой способ работы с SFRA из ChatGPT Web/mobile остаётся отдельным computer-independent cloud/Web adapter через GitHub Issues и GitHub Actions.
