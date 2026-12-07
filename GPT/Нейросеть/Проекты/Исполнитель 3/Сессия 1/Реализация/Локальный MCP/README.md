# Локальный SFRA MCP server

Статус: локальный read-only MCP server с двумя подключёнными инструментами `search_vault` и `read_source`. Единственный транспорт — stdio.

## Требования и установка

Требуется Python 3.11 или новее. Пакеты устанавливаются из каталогов монорепозитория:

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

Для тестов установите последнюю зависимость через `"$MCP_DIR[test]"`. MCP SDK закреплён как `mcp==2.3.0`; `typing-extensions` объявлен явно для Python 3.11 TypedDict schemas. E1/E2/B1/integration imports берутся из локальных package roots, а не копируются в MCP package.

## Конфигурация

Перед запуском задаются три обязательные переменные окружения:

- `SFRA_SIDECAR_ROOT`: абсолютный путь к корню локального sidecar Git checkout, содержащему `state/manifest.json` и `state/structure.sqlite3`.
- `SFRA_VAULT_GIT_ROOT`: абсолютный путь к корню локального Git checkout Vault.
- `SFRA_VAULT_SUBDIR`: непустой относительный путь к каталогу Vault внутри `SFRA_VAULT_GIT_ROOT` (например, `ГП`).

Startup проверяет форму и независимость checkout roots, разрешение Vault subdirectory и наличие обычных manifest/SQLite файлов. Затем composition root вызывает E1 `verify_state_directory` через E3 `bind_pinned_snapshot`, который проверяет локальные checkouts, manifest и индекс и создаёт один `PinnedSnapshot`. Ошибка конфигурации или composition завершает запуск fail-closed.

## Состав сервисов и snapshot continuity

Composition root связывает существующие E1 public read APIs, E3 `E1SourceReader`, E2 `E2SearchAdapter`, B1 `ContextBuilder`, E3 `ContextIntegrationPipeline`, `SearchVaultService` и `ReadSourceService`. Оба MCP handler создаются для одного и того же `SnapshotRef`, полученного из единственного verified `PinnedSnapshot`.

`search_vault` возвращает Context Pack, статус полноты, coverage, diagnostics и snapshot identity. Для адресного чтения caller передаёт `node_id`, точный `content_hash`, один из scopes `node`, `parent`, `neighbors`, `document` и snapshot tuple, полученный из поиска. `read_source` требует полного совпадения с pin сервера и вызывает только существующий `ReadSourceService`; никакого fallback на текущий snapshot нет. Любой non-ok результат имеет пустой список fragments.

Оба инструмента read-only. Текст источника может возвращаться только в локальном tool response. Он не отправляется в Issues/PR, не выводится в startup logs и не записывается в stdout как произвольный диагностический текст. stdout зарезервирован под MCP protocol, startup diagnostics идут в stderr.

## Запуск

~~~bash
sfra-mcp
# или
python -m sfra_mcp_server
~~~

CLI строит verified application graph и публикует ровно два инструмента через MCP stdio. Других transport modes нет.

## Пример подключения к MCP host

Для host, запускающего локальные MCP server через stdio, добавьте запись в его конфигурацию. Это общий формат `command` / `args` / `env`; расположение файла определяется конкретным host.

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

Замените абсолютные пути на локальные пути двух независимых Git checkout. Не помещайте токены, пароли или provider credentials: этот локальный сервер не использует удалённые provider credentials.

## Ограничения

В package нет HTTP/SSE/WebSocket listeners, GitHub SDK/API, credentials, Issue worker/recovery, write tools, произвольного файлового доступа, server-side диалога или persistent session state. MCP process использует локальные E1/E2/E3 APIs и не реализует собственные SQL-запросы или retrieval/ranking policy.

Все CI tests используют только синтетические/disposable fixtures. Они не подключаются к пользовательскому Vault, production sidecar, provider или production credentials. Запуск на собственной машине использует только те local checkouts, которые оператор сам передал через конфигурацию.
