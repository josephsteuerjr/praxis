# Локальный срез исходников Hélène

Запускать из доверенной рабочей копии с проверенным кодом `desk/qa`, `desk/installer` и `release`. Для Git нужен полный локальный SHA-1 commit, для Python версия 3.11+. Подготовьте доступный только вам каталог **вне** монорепозитория; `../private/edition` в примере ещё не существует. Не запускайте под переменными `GIT_DIR`, `GIT_WORK_TREE` или `GIT_INDEX_FILE` другого проекта. Не совмещайте со сборкой или записью в выходной каталог. При любой ошибке остановитесь.

```sh
python -B -X utf8 desk/qa/test_source_slice_wave4.py
python -B -X utf8 desk/qa/source_slice.py --commit FULL_INPUT_COMMIT --to ../private/edition
```

Подставьте 40 знаков из `git rev-parse HEAD` **после** фиксации всех изменений. Отдельно проверьте, что это нужный коммит. Изменений индекса, неотслеживаемых файлов, рабочих копий и истории в срезе нет. Скрипт не делает Git-записей, загрузок или публикаций. `source/` содержит файлы, а соседний `slice.json` хранит входной коммит, режим и Git blob ID каждого файла. Опись остаётся вне поставки. На Windows обычная папка не сохраняет Unix-бит исполнения, поэтому для нового репозитория важна именно опись.

В `git ls-tree` передаются каталоги `desk`, `praxis`, `helene/core`, `release/embedded-relay`, `.github/workflows` и конкретные файлы из `FILES`. Новые входы вне них нужно явно рассмотреть. Корневые данные и посторонние проекты не запрашиваются. Отдельное приложение `desk/praxis-window/` не входит в срез. Из зеркала исключены `praxis/soul/` и `praxis/AGENTS.md`. Фабричные шаблоны `desk/resources/soul/`, штатные инструкции двух каталогов и оба `.env.example` остаются входами. Сначала проверяются пути, типы файлов и отсутствие неоднозначных имён. Затем перед записью каждого объекта проверяются размер (до 16 МиБ), ID и штатный `release/privacy.py` по исходным байтам. Проверка не распознаёт произвольный личный текст, не распаковывает вложенные архивы и не заменяет ревью и проверки перед публикацией. Использовать только на заранее проверенных исходниках продукта.

## Отдельный репозиторий для release/kit.py

Следующие команды выполняет сборщик отдельно, только в новой папке `source`. Не добавляйте remote или связь с историей монорепозитория. Если нужны подготовка новой версии или дополнительные изменения, сделайте их до снятия среза; иначе входная опись перестанет описывать коммит.

```sh
cd ../private/edition/source
git init -q -b package --object-format=sha1
git config core.autocrlf false
```

Из этой же папки запустите `python -B -X utf8` и выполните в Python следующий блок. Он записывает только объекты из описи и индекс нового репозитория. Перед `update-index` сравниваются байты всех файлов с описью без преобразования строк и фильтров checkout.

```python
import json, subprocess
from pathlib import Path
files = json.loads(Path('../slice.json').read_bytes())['files']
paths = ''.join(name + '\n' for name in files).encode('utf8')
ids = subprocess.check_output(['git', 'hash-object', '-w', '--no-filters', '--stdin-paths'], input=paths)
index = ''.join(f'{mode} {oid}\t{name}\0' for name, (mode, oid) in files.items()).encode('utf8')
if ids.decode('ascii').splitlines() != [oid for mode, oid in files.values()]:
    raise ValueError('Changed slice')
else:
    subprocess.run(['git', 'update-index', '-z', '--index-info'], input=index, check=True)
```

Завершите сеанс Python. До коммита проверьте состав и права. Используйте техническое имя: обычный архив сохраняет **полный текст нового коммита**, включая автора и адрес. Не включайте исходную опись или личные данные. После коммита сверяйте опись повторно и записывайте новый SHA отдельно от исходного. Проверьте, что `git status --porcelain` пуст.

```sh
git -c user.name=Helene -c user.email=build@localhost commit -m "Local Helene product snapshot"
git rev-parse HEAD
git status --porcelain
python -B -X utf8 -c "import json,sys; from pathlib import Path; sys.path.insert(0,'release'); import source_archive as s; sys.exit(0 if s.rows(Path.cwd()) == json.loads(Path('../slice.json').read_bytes())['files'] else 'Changed release tree')"
python -B -X utf8 desk/qa/port_matrix_2612.py --release-paths
python -B -X utf8 release/kit.py source --out ../out
```

`release/kit.py source` применяет неизменённые проверки ко **всему** новому коммиту. Для точного повторения используйте полученный ZIP и его проверенный SHA коммита: [восстановление](../../START-HERE.md). Повторное создание нового коммита из того же среза не гарантирует тот же SHA. Исходный ZIP сам по себе не подтверждает нативную сборку или приёмку. Пять клиентских сборок, доноры и отдельные проверки для Windows, обеих macOS, Debian, Fedora и ARM64 server описаны в [руководстве](../../release/README.md); x64 server отдельно описан в [матрице](../docs/port-matrix-2612.md). Срез не меняет номер выпуска, версию доноров или канал обновления.
