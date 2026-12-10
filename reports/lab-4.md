# Отчёт: лабораторная 4, финальный этап

- Траектория: Python Core.
- Уровень: основной.
- Этап А с повторами и восстановлением описан в `lab-4-stage-a.md`.

## Выполненные требования финального этапа

- Зафиксирован plugin API на базе entry points группы
  `online_school.analyzers`. Документация описывает фабрику анализатора,
  обязательные `analyzer_id` и `analyzer_version`, контракт `analyze`, а также
  классификацию постоянных и временных ошибок.
- Добавлены команды `analysis-state backup` и `analysis-state restore`.
  Резервная копия создаётся через SQLite backup API, проверяется и атомарно
  записывается в целевой файл. Перед восстановлением проверяются целостность,
  обязательные таблицы и внешние ключи; целевая база заменяется содержимым
  резервной копии.
- Добавлено отдельное хранилище `TeacherDecision` с полями
  `decision_id`, `report_id`, `teacher_id`, `outcome`, `rationale` и
  `created_at`. Решение создаётся только явной CLI-командой преподавателя,
  политика `policy_violation` требует непустое обоснование. Несколько решений
  сохраняются как история; анализатор не создаёт их автоматически.
- Добавлены команды `teacher-decision`, `teacher-decisions` и `student-report`.
  Последняя выдаёт отчёты по сдаче только при совпадении указанного `student_id`;
  локальный CLI не предоставляет аутентификацию и не заявляется как удалённая
  граница безопасности.
- Описаны сборка wheel и установка пакета в отдельное виртуальное окружение.
  Проверены консольные команды из установленного wheel.

## Проверки

```powershell
.\.venv\Scripts\python -m pytest
.\.venv\Scripts\python -m compileall -q src\online_school tests
git diff --check
python -m pip wheel --no-deps --wheel-dir dist .
```

Результат полного набора: 84 теста прошли. Wheel
`online_school-1.0.0-py3-none-any.whl` собран и установлен с `--no-deps` в
чистое виртуальное окружение. В нём успешно проверены `analysis-state --help`,
`school-import --help`, а также создание и восстановление SQLite-базы.
Отдельные тесты проверяют регистрацию plugin через entry point и полный
round-trip резервной копии вместе с данными сдачи, задания, отчёта и истории
попыток.
Сквозной тест проверяет отправку, анализ, отсутствие автоматического решения,
сохранение нескольких решений преподавателей и выдачу отчёта только для
совпадающего `student_id`.

Контрольный локальный прогон примера `sub-persistent-001` с `LengthAnalyzer`:
статус `succeeded`, одна попытка, ноль повторов, сохранённая длительность
`1 ms`. Это единичное измерение диагностического поля, а не утверждение о
производительности или production-нагрузке. Воспроизвести его можно командами:

```powershell
.\.venv\Scripts\analysis-state submit examples\submission.json --assignments examples\assignments.json --database data\lab-4-check.sqlite3
.\.venv\Scripts\analysis-state analyze sub-persistent-001 --assignments examples\assignments.json --analyzer length --idempotency-key lab4-final-measurement --base-delay 0 --jitter 0 --database data\lab-4-check.sqlite3
.\.venv\Scripts\analysis-state diagnostics --job-id "<JOB_ID>" --database data\lab-4-check.sqlite3
```

## Как проверить вручную

Собрать пакет и проверить entry points CLI:

```powershell
python -m pip wheel --no-deps --wheel-dir dist .
python -m venv .venv-release-check
.\.venv-release-check\Scripts\python -m pip install --no-deps dist\online_school-1.0.0-py3-none-any.whl
.\.venv-release-check\Scripts\analysis-state --help
.\.venv-release-check\Scripts\school-import --help
```

После отправки и анализа из README введите решение преподавателя и запросите
отчёт владельца. Проверьте два разных `teacher_id` для одного отчёта и убедитесь,
что оба решения остаются в истории. Для `policy_violation` пустое основание
должно быть отклонено.

Для защиты можно локально добавить разрешённую строку шаблона в данные задания,
запустить `tests/test_analysis.py::test_template_analyzer_reports_allowed_exact_lines`
и показать, как меняется evidence без автоматического выставления решения.

Создать резервную копию и восстановить её в отдельную базу:

```powershell
.\.venv-release-check\Scripts\analysis-state backup data\analysis-backup.sqlite3 --database data\analysis.sqlite3
.\.venv-release-check\Scripts\analysis-state restore data\analysis-backup.sqlite3 --database data\analysis-restored.sqlite3
.\.venv-release-check\Scripts\analysis-state status "<JOB_ID>" --database data\analysis-restored.sqlite3
.\.venv-release-check\Scripts\analysis-state report "<JOB_ID>" --database data\analysis-restored.sqlite3
```

Команда `restore` заменяет содержимое целевой базы. Не запускайте её, пока
другие процессы используют эту базу; перед восстановлением сохраните нужные
данные отдельной копией.

## Ограничения

- Просьба к другому студенту или преподавателю независимо повторить установку
  в чистом окружении остаётся внешним шагом; в рамках этой проверки wheel
  проверен локально, но результат независимого запуска не заявляется.
- Плагины должны быть установлены в то же окружение, что и пакет.
- Восстановление проверяет формат и целостность SQLite, но не является
  миграцией произвольных старых схем.
- Wheel и временное окружение проверки не добавляются в репозиторий.
- Проверка `student_id` — демонстрационный фильтр локальной команды, а не
  аутентификация; для многопользовательского доступа необходим защищённый слой
  авторизации.
- Ограничения локального восстановления заданий, перечисленные в отчёте
  этапа А, сохраняются.
