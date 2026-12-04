# Приём сдач и анализ сходства

Учебный пакет онлайн-школы. Лабораторная 1 принимает JSONL со сдачами,
проверяет схему, различает новую сдачу, дубликат и конфликт идентификатора,
а лабораторная 2 добавляет потоковое сравнение сходства.

Траектория: Python Core, основной уровень. Памятки с готовым контрактом в материалах не было, поэтому контракт зафиксирован ниже и в коде.

## Контракт сдачи

Обязательные поля объекта:

| Поле | Правило |
| --- | --- |
| `submission_id` | непустая строка; новая версия работы получает новый идентификатор |
| `student_id` | непустая строка, пробелы не считаются значением |
| `assignment_id` | непустая строка из `assignments.json` |
| `timestamp` | ISO 8601 с временной зоной: `+03:00` или `Z` |
| `text` | строка |
| `code` | строка; программа её не запускает |
| `ai_declaration` | объект с `used` (bool) и `description` (строка) |

При `used: true` описание непустое. При `used: false` описание можно опустить, тогда оно сохраняется как пустая строка. Любое другое поле — нарушение схемы.

Хеш содержимого — SHA-256 канонического JSON полей `assignment_id`, `student_id`, `text`, `code` и `ai_declaration`. В хеш не входят `submission_id` и `timestamp`.

Ошибки:

| `code` | Когда |
| --- | --- |
| `format_error` | строка не является JSON |
| `schema_violation` | JSON есть, но поля, типы, зона времени, декларация или задание неверны |
| `conflict` | тот же `submission_id`, другой хеш; первая сдача остаётся |

Тот же идентификатор и тот же хеш — дубликат: в хранилище по-прежнему первая сдача, счётчик не растёт.

Каталог заданий:

```json
{"assignments": [{"assignment_id": "py-intro-1", "title": "Функции и тесты"}]}
```

## Запуск

Из корня репозитория, PowerShell:

```powershell
python -m venv .venv
.\.venv\Scripts\python -m pip install -e ".[dev]"
.\.venv\Scripts\python -m pytest
.\.venv\Scripts\school-import examples\submissions.jsonl --assignments examples\assignments.json
.\.venv\Scripts\school-import examples\invalid_submissions.jsonl --assignments examples\assignments.json
```

Тот же импорт модулем: `.\.venv\Scripts\python -m online_school examples\submissions.jsonl --assignments examples\assignments.json`.

Код возврата `0` — отчёт напечатан. Ошибки строк лежат в `errors`. Код `2` — не открылся файл или каталог.

Проверка без CLI:

```python
from online_school import Assignment, AssignmentCatalog, validate_submission

catalog = AssignmentCatalog((Assignment("py-intro-1", "Функции и тесты"),))
submission = validate_submission({...}, catalog)
```

Отказ — исключение `IntakeRejected`. У каждой причины есть `code`, `field` и `message`.

## Анализаторы и источники

`LengthAnalyzer` и `TemplateAnalyzer` реализуют общий контракт `Analyzer`.
Реестр `AnalyzerRegistry` выбирает фабрику по идентификатору. Новый анализатор
можно зарегистрировать без изменения центрального сервиса:

```python
from online_school import (
    AnalysisService, DefaultAnalysisContext, default_analyzer_registry,
)

registry = default_analyzer_registry()
service = AnalysisService(registry)
report = service.analyze(
    submission,
    "length",
    DefaultAnalysisContext(assignment),
)
```

Для источников есть `InMemorySubmissionSource` и контекстный
`JsonlSubmissionSource`. Последний закрывает файл даже при исключении или
досрочном прекращении обработки.

## Лабораторная 2: потоковое сравнение

Модуль `online_school.similarity` содержит:

- `token_features` — ленивое поэтапное выделение токенов и 3-грамм;
- `compare_token_code` — baseline с Jaccard;
- `compare_ast_code` — AST-сравнение с нормализацией имён;
- `compare_submissions` — сравнение только одного задания и разных студентов.

## Лабораторная 3: ограниченный исполнитель

Модуль `online_school.jobs` содержит `AnalysisJob`, `AnalysisExecutor`,
bounded queue, лимит потоков, тайм-ауты, отмену и отдельные статусы
`succeeded`, `failed`, `timed_out` и `cancelled`. Синхронный анализатор
выполняется в `ThreadPoolExecutor`, поэтому CPU/блокирующий вызов не выполняется
в event loop. Адаптеры должны кооперативно проверять переданный event отмены:
потоки Python не позволяют принудительно остановить произвольный зависший вызов.
`shutdown()` сигнализирует отмену и дожидается завершения выполняющихся адаптеров.

Пакетный CLI:

```powershell
.\.venv\Scripts\analysis-jobs examples\submissions.jsonl --assignments examples\assignments.json --analyzer length --concurrency 3 --queue-limit 20
```

Он печатает JSON со статусами jobs и ошибками входных строк. Очередь
ограничивает ожидающую нагрузку сверх доступных worker slots; batch CLI
дренирует её и продолжает обработку всего файла. Прямой вызов `submit` при
полной очереди возвращает `queue_full` до создания job, а исходная сдача не
изменяется. `SlowAnalysisAdapter` предназначен для детерминированных тестов
задержки, ошибки и кооперативной отмены.

Сравнение моделей исполнения:

```powershell
.\.venv\Scripts\python -m online_school.job_benchmarks --output reports\lab-3-stage-a-measurements.json
```

Скрипт сравнивает последовательное/поточное выполнение задерживающихся задач
и последовательный/process-pool CPU workload на одинаковых входных данных.

`SimilarityScore.score` равен `None` при пустых признаках или некорректном
коде. Поле `status` различает `ok`, `insufficient_data` и `invalid_code`.
`evidence` содержит диапазоны строк разрешённых шаблонов и не является
вердиктом о нарушении.

Учебный корпус находится в `examples/similarity_corpus.jsonl`, его происхождение
и разбиение описаны в `examples/similarity_corpus_manifest.json`, а разметка
пар — в `examples/similarity_pair_labels.jsonl`. В корпусе 30 синтетических
сдач и 42 размеченные пары; данные не предназначены для выводов о реальных
студентах.

Эксперимент запускается воспроизводимо:

```powershell
.\.venv\Scripts\python -m online_school.experiments --output reports\lab-2-experiment.json
```

Он выбирает порог только на tuning split, считает confusion matrix,
precision/recall/F1 и долю неопределённых результатов на evaluation split,
а также три повтора профилирования извлечения признаков для 100, 1000 и 5000
синтетических записей.

## Где что происходит

- Схема проверяется в `validate_submission`. Её вызывают и сервис, и импорт, и CLI.
- Аннотации описывают типы. Плохой JSON отклоняет функция проверки, не аннотация.
- Вызывающий код библиотеки видит `IntakeRejected`. Пользователь CLI видит JSON-отчёт, без трассировки по строкам данных.
- Файл сдачи открывает и закрывает CLI. Доменные функции получают уже прочитанные строки или словарь и не читают stdin.
- Анализатор получает `Submission` и `AnalysisContext`, но не управляет файлами.

## Ограничения

`school-import` и пакетный `analysis-jobs` работают в памяти одного запуска.
Для сохранённой истории лабораторной 3 используйте `analysis-state`. Код из
сдачи не исполняется. Лимит конкурентности действует внутри одного процесса;
несколько одновременно запущенных CLI-процессов не используют общий глобальный
лимит.

## Лабораторная 3: SQLite и повторный запуск

`analysis-state` использует SQLite из стандартной библиотеки. Команды `submit`,
`analyze`, `status` и `report` работают с одной базой данных (по умолчанию
`data/analysis.sqlite3`). Каждая команда запускается отдельным процессом, поэтому
пример ниже одновременно проверяет сохранение и чтение после перезапуска:

```powershell
.\.venv\Scripts\analysis-state submit examples\submission.json --assignments examples\assignments.json --database data\analysis.sqlite3
.\.venv\Scripts\analysis-state analyze sub-persistent-001 --assignments examples\assignments.json --analyzer length --idempotency-key demo-analysis-1 --database data\analysis.sqlite3
.\.venv\Scripts\analysis-state status "<JOB_ID из результата analyze>" --database data\analysis.sqlite3
.\.venv\Scripts\analysis-state report "<JOB_ID из результата analyze>" --database data\analysis.sqlite3
```

Для того же `idempotency_key` и тех же `submission_hash`, analyzer и config
возвращается исходное задание. Повтор ключа с другой нагрузкой даёт
`idempotency_conflict`. После ошибки новый запуск выполняется с новым ключом и
получает следующий `attempt_no`; предыдущая попытка остаётся в истории.

Отчёт и статус `succeeded` записываются одной SQLite-транзакцией. Сдачи
неизменяемы: обновлённая работа должна иметь новый `submission_id`. При старте
CLI незавершённое задание считается прерванным, если процесс-владелец уже
завершился; оно сохраняется как `failed` с `error_code=interrupted`. При этом
повторный запрос с тем же ключом возвращает сохранённое состояние, а повторная
попытка требует нового ключа.
