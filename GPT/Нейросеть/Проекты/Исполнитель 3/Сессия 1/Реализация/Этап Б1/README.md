# SFRA Context Builder — Этап Б1

Независимое ядро сборки Context Pack. Пакет не импортирует GitHub Actions, MCP SDK, E1/E2 runtime или SQLite.

## Состав

- нормализация и валидация SearchRequest / SearchBatch;
- SHA-256 точных UTF-8 байтов каждого raw_text;
- дедупликация только по Node ID + Content Hash;
- обнаружение конфликтующих версий одного Node ID;
- детерминированное ранжирование;
- разрешение required_with / parent_context_required через узкий DependencyResolver;
- SCC для циклов и неделимые dependency groups;
- Known, Version Changes, Coverage и Parallel Sources;
- атомарное бюджетирование целых узлов/групп без усечения: `budget_tokens` учитывает Included и provenance, а служебные Coverage/Deferred/Diagnostics входят в `response_tokens_estimated`;
- Context Pack по контракту Этапа А.

## Установка и тесты

```bash
python -m pip install -e ".[test]"
python -m pytest -q
```

Для подсчёта используется только `tiktoken==0.14.0`, encoding по умолчанию `o200k_base`. Если пакет/кодировка недоступны, инициализация TokenCounter завершается явной ошибкой. Молчаливого fallback на длину строки нет.

## API

```python
from sfra_context_builder import ContextBuilder, TiktokenCounter

builder = ContextBuilder(token_counter=TiktokenCounter("o200k_base"))
pack = builder.build(request_json, search_batch_json)
```

Для разрешения отсутствующих обязательных узлов передаётся объект с методом:

```python
resolve_node(node_id: str, snapshot: SnapshotIdentity) -> Mapping | None
```

При использовании resolver параметр `snapshot` обязателен. Resolver должен читать только закреплённую пару source/sidecar commit. Ядро не открывает SQLite и не выбирает ветки само.

`SnapshotIdentity` — минимальный B1 Protocol с единственным полем `snapshot_id: str`. Существующий `SnapshotRef` v1 соответствует ему без изменения своих полей и правил проверки; v2-shaped identity может передаваться структурно без импорта E3-типа. Protocol нужен только для точной передачи идентичности: он не подтверждает проверку snapshot и не даёт права читать источник.

## Приоритет структурных групп

Если E2 помечает кандидата причиной `focused_structural_group`, B1 ставит такие кандидаты перед обычными результатами до сравнения tier/BM25. Это уже рассчитанный E2 group-level сигнал: он означает, что набор sibling sections вместе покрывает лексическую часть запроса. Внутри focused и обычного классов сохраняется прежняя детерминированная сортировка по tier/BM25/original_order/node_id. Required-preservation groups, как и прежде, обрабатываются раньше всех normal candidates. Схема SearchBatch и публичные поля не меняются.

## Границы Б1

В этом этапе нет SearchAdapter к E2, SourceReader/read_source, GitHub Issue worker, recovery workflow и end-to-end. Эти компоненты подключаются отдельно после приёмки ядра.
## Поиск с исключениями и literal task markers

- `excluded_paths` — безусловная граница источников: исключённый путь не может попасть ни в retrieval-кандидаты, ни в добавленный через DependencyResolver родительский/обязательный контекст.
- `literal_line_markers` ограничивают именно retrieval-кандидаты, возвращённые поиском. Resolver-added `required_dependency` / `required_parent_context` могут не содержать task marker: это поясняющий контекст для уже найденной задачи, а не самостоятельная задача.
- Такой контекст всё равно проходит проверку exact snapshot, Node ID/Content Hash и path exclusions. Если обязательная зависимость находится в исключённом пути или не проходит проверку целостности, atomic dependency group остаётся unresolved/partial.
