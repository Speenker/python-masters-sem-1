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

## Лабораторная 4, этап А: повторы и восстановление

`analysis-state analyze` ограничивает число запусков через `--max-attempts`,
`--base-delay`, `--max-delay` и `--jitter`. Ожидание растёт экспоненциально и
ограничено `max-delay`; jitter использует диапазон вокруг базовой задержки.
Генератор случайного значения внедряется в `RetryPolicy`, поэтому тесты могут
задавать точную последовательность. Автоматически повторяется только
`TransientAnalysisError`; `PermanentAnalysisError` и неизвестные исключения
считаются постоянными и не повторяются.

```powershell
.\.venv\Scripts\analysis-state analyze sub-persistent-001 --assignments examples\assignments.json --analyzer length --idempotency-key lab-4-run-1 --max-attempts 3 --base-delay 0.1 --max-delay 2 --jitter 0.2 --database data\analysis.sqlite3
.\.venv\Scripts\analysis-state diagnostics --job-id "<JOB_ID>" --database data\analysis.sqlite3
```

Для внешнего plugin используйте entry point группы
`online_school.analyzers`: точка входа должна возвращать фабрику анализатора с
`analyzer_id`, `analyzer_version` и `analyze(submission, context)`. Ошибку
временной зависимости plugin обозначает как `TransientAnalysisError` с
машиночитаемым `error_code`; некорректный ввод и другие постоянные ошибки —
как `PermanentAnalysisError`. Не помещайте содержимое работы или ответ
провайдера в текст ошибки. Исполнитель сохраняет только безопасный код ошибки
и общее сообщение.

Попытки сохраняются в SQLite отдельно от задания и канонического отчёта.
Если CLI остановился после вычисления, но до сохранения, при следующем запуске
`analysis-state` пометит job как `failed/interrupted`; повторите вычисление
командой `resume <JOB_ID>`. Если отчёт уже сохранён, но подтверждение запуска
потерялось, повтор `analyze` с тем же ключом вернёт существующий job и отчёт.
Уникальность `reports.job_id` и транзакция результата не допускают двух
канонических отчётов.

Каждая попытка пишет в stderr отдельную JSON-строку с
`correlation_id`, `job_id`, `attempt_no`, `status`, `duration_ms`,
`error_code` и `analyzer_version`. Диагностический отчёт показывает те же
события, число заданий по статусам, суммарное время и число повторов. Код
сдачи, секреты и текст исключения в эти журналы не входят.

Восстановление — локальный startup-проход по PID-владельцу задания; это не
распределённая очередь и не защита от PID reuse. Несколько экземпляров CLI
не координируют общий лимит конкурентности.

## Лабораторная 4, финальный этап: упаковка и восстановление SQLite

### Plugin API

Плагин устанавливается в то же окружение, что и `online-school`, и объявляет
entry point группы `online_school.analyzers`. Значением entry point служит
фабрика или класс анализатора; имя entry point становится `analyzer_id`.

```python
from online_school.analysis import (
    AnalysisContext,
    AnalysisReport,
    RubricFeedback,
)
from online_school.models import Submission


class ExampleAnalyzer:
    analyzer_id = "example"
    analyzer_version = "1.0"

    def analyze(
        self,
        submission: Submission,
        context: AnalysisContext,
    ) -> AnalysisReport:
        return AnalysisReport(
            self.analyzer_id,
            self.analyzer_version,
            RubricFeedback(None, "Проверка завершена."),
        )
```

```toml
[project.entry-points."online_school.analyzers"]
example = "example_plugin:ExampleAnalyzer"
```

Временные ошибки зависимости плагин обозначает `TransientAnalysisError`,
постоянные — `PermanentAnalysisError`. Не включайте исходный текст сдачи или
ответ внешнего сервиса в сообщение исключения.

### Резервное копирование и восстановление

```powershell
.\.venv\Scripts\analysis-state backup data\analysis-backup.sqlite3 --database data\analysis.sqlite3
.\.venv\Scripts\analysis-state restore data\analysis-backup.sqlite3 --database data\analysis.sqlite3
```

`backup` создаёт проверенную копию через SQLite backup API и атомарно заменяет
файл назначения. `restore` проверяет целостность, обязательные таблицы и
внешние ключи копии перед восстановлением. Восстановление заменяет содержимое
целевой базы; остановите другие процессы, которые могут в неё писать, и
сохраните отдельную резервную копию текущего файла перед операцией.

### Сборка wheel и проверка CLI в чистом окружении

Из корня репозитория:

```powershell
python -m pip wheel --no-deps --wheel-dir dist .
python -m venv .venv-release-check
.\.venv-release-check\Scripts\python -m pip install --no-deps dist\online_school-1.0.0-py3-none-any.whl
.\.venv-release-check\Scripts\analysis-state --help
.\.venv-release-check\Scripts\school-import --help
```

Wheel не требует runtime-зависимостей вне стандартной библиотеки Python.
После проверки временное окружение и каталог `dist` можно удалить; их не нужно
добавлять в репозиторий.

### Ручное решение преподавателя и отчёт студента

После успешного анализа преподаватель читает результат командой `report`,
затем явно сохраняет своё решение. Каждая команда добавляет отдельное
неизменяемое решение; история доступна по `report_id`:

```powershell
.\.venv\Scripts\analysis-state report "<JOB_ID>" --database data\analysis.sqlite3
.\.venv\Scripts\analysis-state teacher-decision "<JOB_ID>" --teacher-id teacher-1 --outcome needs_clarification --rationale "Попросить пояснить использование шаблона." --database data\analysis.sqlite3
.\.venv\Scripts\analysis-state teacher-decisions "<JOB_ID>" --database data\analysis.sqlite3
```

Допустимые `--outcome`: `no_issue`, `needs_clarification` и
`policy_violation`. Для `policy_violation` обязательно непустое `--rationale`.
Анализатор не создаёт решение и не выводит его из score.

Студент получает собственные результаты по `submission_id` и проверяемому
`student_id`:

```powershell
.\.venv\Scripts\analysis-state student-report sub-persistent-001 --student-id student-demo --database data\analysis.sqlite3
```

Команда возвращает только отчёты, связанные с этой сдачей, и не выдаёт историю
решений преподавателей. Проверка `student_id` в локальном CLI не является
аутентификацией или границей безопасности; этот интерфейс предназначен для
демонстрации учебного сценария, а не для удалённого пользовательского доступа.

### Схема сохранённых данных и переходы job

SQLite хранит `submissions` (неизменяемые сдачи и AI-декларации), `jobs`
(параметры, статус и ключ идемпотентности), `job_attempts` (история попыток),
`reports` (не более одного канонического отчёта на job) и
`teacher_decisions` (добавляемая история ручных решений с внешним ключом на
отчёт). Запись итогового отчёта и успешного статуса выполняется одной
транзакцией.

Основной путь job: `queued -> running -> succeeded|failed|timed_out|cancelled`.
Повторяемая временная ошибка завершает запись попытки как `failed` или
`timed_out` и возвращает job в `queued`; следующая попытка получает новый
`attempt_no`. При старте CLI потерянное задание становится `failed` с
`error_code=interrupted`; `resume` переводит его в `queued`, не удаляя старые
попытки. Неизвестные ошибки не повторяются автоматически.

Полный сценарий приёмки: отправить сдачу с AI-декларацией через `submit`,
проанализировать через `analyze`, прочитать основания через `report`,
сохранить ручное решение через `teacher-decision` и показать результат
владельцу через `student-report`. Попробуйте также запросить отчёт с чужим
`student_id`: команда не должна раскрыть результат.
