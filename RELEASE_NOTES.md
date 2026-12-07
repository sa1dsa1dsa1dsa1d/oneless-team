# BLACKBONE — Release notes / Заметки к релизу

> Release draft / Черновик релиза  
> Suggested version / Предлагаемая версия: **v0.1.0**  
> Status / Статус: **Pre-release candidate — verify before publishing / Кандидат предварительного релиза — проверить перед публикацией**

## English

### What is included

- Python desktop application source: `app/Blackbone.py`.
- Dependency manifest: `requirements.txt`.
- Browser-based visual showcase and GitHub Pages site: `site/index.html`, `site/assets/js/script.js`, `site/assets/css/style.css`.
- Preview image: `site/assets/images/preview.webp`.
- MIT license: `LICENSE.mit`.

### Before publishing this release

1. Test on a clean Windows 10/11 machine with the supported Python version.
2. Install dependencies from `requirements.txt`.
3. Verify normal startup and `python app/Blackbone.py --demo`.
4. Verify live WASAPI Loopback capture with at least one supported output device.
5. Check the Player module with a Windows media application that publishes a media session.
6. If publishing a Windows executable, build it on Windows, test it on a clean machine, and attach only the tested output.
7. Generate a SHA-256 checksum for every manually uploaded binary and include it in the release description.
8. Confirm that no credentials, account files, local settings, logs, or personal data are included.

### Recommended release assets

| Artifact | Required? | Notes |
|---|---|---|
| GitHub Source code (ZIP) | Yes | Automatically generated from the release tag. |
| GitHub Source code (TAR.GZ) | Yes | Automatically generated from the release tag. |
| BLACKBONE Windows executable | Optional | Upload only after a successful Windows build and clean-machine test. |
| SHA256SUMS.txt | Required for uploaded binaries | Include the SHA-256 hash and exact filename of each binary. |
| Release notes | Yes | Describe changes, requirements, limitations, and known issues. |

No prebuilt executable is currently tracked in this repository. Do not claim that an installer or executable is available unless it has actually been built and attached.

### Tagging and versioning

Use a Git tag that matches the release version, for example `v0.1.0`. The tag must point to the exact commit being released. Prefer annotated tags and never move or reuse a published version tag. For later releases, increment the version according to the scope of changes:

- `v0.1.1` — backward-compatible fixes.
- `v0.2.0` — backward-compatible features or significant improvements.
- `v1.0.0` — first stable release, only after the project is tested and its compatibility claims are validated.

Suggested Git commands (run from a clean checkout after deciding the final version):

```bash
git checkout main
git pull --ff-only
git tag -a v0.1.0 -m "BLACKBONE v0.1.0"
git push origin v0.1.0
```

Create the GitHub Release from that tag and paste the relevant release notes. Do not create a stable release until the validation checklist above is complete.

### Known limitations

- Native system-audio capture currently targets Windows and uses WASAPI Loopback.
- Linux and macOS capture backends are not included.
- Media metadata and playback controls depend on Windows media-session support and the source application.
- Third-party music-service integrations may require separate credentials and can be affected by provider API changes.
- A prebuilt, signed Windows installer is not currently provided.

## Русский

### Что входит в релиз

- Исходный код настольного Python-приложения: `app/Blackbone.py`.
- Список зависимостей: `requirements.txt`.
- Браузерная визуальная демонстрация и сайт GitHub Pages: `site/index.html`, `site/assets/js/script.js`, `site/assets/css/style.css`.
- Изображение предпросмотра: `site/assets/images/preview.webp`.
- Лицензия MIT: `LICENSE.mit`.

### Что проверить перед публикацией

1. Проверить приложение на чистой системе Windows 10/11 с поддерживаемой версией Python.
2. Установить зависимости из `requirements.txt`.
3. Проверить обычный запуск и команду `python app/Blackbone.py --demo`.
4. Проверить захват WASAPI Loopback хотя бы с одним поддерживаемым устройством вывода.
5. Проверить модуль Player с приложением Windows, которое публикует медиасессию.
6. Если публикуется EXE, собрать его на Windows, проверить на чистой системе и прикрепить только проверенный файл.
7. Для каждого вручную загруженного бинарного файла создать SHA-256 checksum и добавить его в описание релиза.
8. Убедиться, что в релиз не попали токены, файлы аккаунтов, локальные настройки, логи и личные данные.

### Рекомендуемые артефакты релиза

| Артефакт | Обязателен? | Примечание |
|---|---|---|
| GitHub Source code (ZIP) | Да | GitHub создаёт архив автоматически по тегу релиза. |
| GitHub Source code (TAR.GZ) | Да | GitHub создаёт архив автоматически по тегу релиза. |
| Исполняемый файл BLACKBONE для Windows | Необязательно | Загружать только после успешной сборки и проверки на чистой системе. |
| SHA256SUMS.txt | Обязателен для загруженных бинарников | Указать SHA-256 и точное имя каждого файла. |
| Release notes | Да | Описать изменения, требования, ограничения и известные проблемы. |

Готового EXE в репозитории сейчас нет. Нельзя писать, что установщик или исполняемый файл доступен, пока он действительно не собран и не прикреплён.

### Теги и версии

Используй Git-тег в формате версии, например `v0.1.0`. Тег должен указывать на точный коммит, который публикуется. Предпочтительны аннотированные теги. Не перемещай и не используй повторно уже опубликованный тег.

- `v0.1.1` — исправления без нарушения обратной совместимости.
- `v0.2.0` — новые функции или значительные улучшения с сохранением обратной совместимости.
- `v1.0.0` — первый стабильный релиз, только после тестирования проекта и проверки заявленной совместимости.

Пример команд Git (выполнять из чистой копии репозитория после утверждения версии):

```bash
git checkout main
git pull --ff-only
git tag -a v0.1.0 -m "BLACKBONE v0.1.0"
git push origin v0.1.0
```

После этого создай GitHub Release на основе тега и вставь соответствующие заметки к релизу. Не публикуй стабильный релиз, пока не пройдены проверки выше.

### Известные ограничения

- Нативный захват системного звука сейчас рассчитан на Windows и использует WASAPI Loopback.
- Backend для захвата звука в Linux и macOS отсутствует.
- Метаданные и управление плеером зависят от Windows Media Session и приложения-источника.
- Интеграции музыкальных сервисов могут требовать отдельные учётные данные и зависеть от изменений API провайдеров.
- Готовый подписанный установщик Windows сейчас не предоставляется.
