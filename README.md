# BLACKBONE — Audio Visualizer

**BLACKBONE** is a modular Python desktop audio visualizer developed by the **oneless** team. It captures system audio, analyzes the signal, and presents it through synchronized visualization modules.

<p align="center">
  <img src="preview.webp" alt="BLACKBONE audio visualization preview" width="100%">
</p>

<p align="center">
  <a href="https://sa1dsa1dsa1d.github.io/oneless-team/">Live visual demo</a> ·
  <a href="https://github.com/sa1dsa1dsa1dsa1d/oneless-team">Source code</a> ·
  <a href="Blackbone-realese.py">Main Python application</a>
</p>

**Languages:** English | [Русский](#русская-версия)

---

## Overview

BLACKBONE provides real-time audio analysis and a configurable desktop interface. Native system-audio capture currently targets Windows and uses WASAPI Loopback.

### Features

- Real-time system-audio capture on Windows through WASAPI Loopback.
- Demo signal mode for testing without a live audio source.
- Ten visualization and analysis modules.
- FFT spectrum analysis, spectrogram, waveform, and oscilloscope.
- Loudness analysis, stereo visualization, VU meter, and pitch detection.
- Windows media-session integration for supported media applications.
- Multiple themes and layout presets.
- Rearranging, resizing, hiding, and configuring visualization modules.
- Configurable keyboard shortcuts and locally saved settings.
- Screenshot capture.

### Visualization modules

| Module | Description |
|---|---|
| Waveform | Displays the audio signal over time. |
| Spectrogram | Shows how frequency content changes over time. |
| Spectrum | Displays the frequency spectrum. |
| Oscilloscope | Visualizes the waveform in an oscilloscope-style view. |
| Stereometer | Displays stereo signal information. |
| Loudness | Provides loudness measurements using K-weighting and an LUFS-oriented display. |
| Tone | Estimates musical pitch and note deviation. |
| VU Meter | Displays the signal level. |
| Cube | Provides a configurable 3D visualization. |
| Player | Displays media-session information and supported playback controls. |

## Requirements and compatibility

- Windows 10 or Windows 11 for native system-audio capture.
- Python 3.10 or newer is recommended.
- A Windows audio output device with an available WASAPI Loopback endpoint is required for live capture.
- Install dependencies from [requirements.txt](requirements.txt).

Native Linux and macOS audio-capture backends are not currently included. The Player module depends on Windows media-session support and on the source application publishing media metadata. Spotify, SoundCloud, and Yandex Music integrations may require separate credentials, API access, scopes, and optional packages.

## Installation

Clone the repository:

```bash
git clone https://github.com/sa1dsa1dsa1dsa1d/oneless-team.git
cd oneless-team
```

Create and activate a virtual environment (recommended):

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
```

If PowerShell activation is restricted, use Command Prompt:

```bat
.venv\Scripts\activate.bat
```

Install dependencies:

```bash
python -m pip install --upgrade pip
pip install -r requirements.txt
```

## Run the application

Start the desktop application:

```bash
python Blackbone-realese.py
```

Start demo mode without live audio input:

```bash
python Blackbone-realese.py --demo
```

Demo mode is useful for checking the interface and visualization modules when a suitable loopback device is unavailable.

## Controls

The application also provides an in-app help screen (F1). Default shortcuts include:

| Key | Action |
|---|---|
| F1 | Help |
| M | Open the main menu |
| Space | Freeze / resume visualization |
| R | Reset meters |
| T | Change theme |
| L | Change layout |
| P | Save a screenshot |
| A | Spectrum reference |
| Q | Quit |
| Esc | Close a panel or exit |
| 1–0 | Toggle the corresponding visualization modules |

Player shortcuts (availability depends on the active media session):

| Key | Action |
|---|---|
| K | Play / pause |
| J | Previous track |
| ; | Next track |
| , / . | Seek backward / forward by five seconds |
| O | Toggle repeat |
| F | Toggle favorite |
| Y | Show / hide lyrics |
| = / - | Increase / decrease volume |

Mouse interaction:

- Right-click a module to open its settings.
- Use the mouse wheel to adjust the parameter under the pointer.
- Drag dividers to resize panels.
- Drag module headers to reorder modules.
- Double-click a module to maximize or restore it.

## Configuration and local data

The application stores local data next to the Python script:

| File or directory | Purpose |
|---|---|
| blackbone_settings.json | Theme, layout, FPS, scaling, transparency, audio device, module order/visibility, and shortcuts. |
| blackbone_accounts.json | Tokens and OAuth data for integrations, when configured. |
| blackbone_favorites.json | Local favorites list. |
| screenshots/ | Screenshots saved from the application. |

**Security:** Do not publish or commit blackbone_accounts.json. It may contain private access tokens and application credentials. Keep secrets out of issues, screenshots, logs, and release assets.

## Optional integrations

- **Pycaw:** install with pip install pycaw to use the optional Windows volume-control backend.
- **Yandex Music:** install with pip install yandex-music and configure a valid token locally.
- **Spotify / SoundCloud:** create and configure your own developer application and credentials. API access and scopes are controlled by each provider.

Third-party services may change their API policies. Integration availability is not guaranteed by this project.

## Build a Windows executable

The repository currently contains Python source code, not a prebuilt installer or signed executable. You can experiment with a local PyInstaller build on Windows:

```bash
pip install pyinstaller
pyinstaller --noconsole --onefile --name BLACKBONE Blackbone-realese.py
```

The output is placed in dist/. This is a starting point, not a verified production packaging recipe. WinRT components, resources, and optional integrations may require additional PyInstaller configuration. Build Windows binaries on Windows and test the resulting artifact on a clean Windows environment before distributing it.

## Troubleshooting

**No visual response to system audio**
1. Confirm that audio is playing through the expected Windows output device.
2. Check that the selected WASAPI Loopback device matches that output.
3. Confirm that pyaudiowpatch is installed in the active Python environment.
4. Check whether the source application uses an exclusive audio mode or ASIO path.
5. Run python Blackbone-realese.py --demo to distinguish capture problems from UI problems.

**Player metadata is missing**
- Confirm that the media application publishes a Windows media session.
- Some applications do not expose artwork, lyrics, seeking, or every playback command.
- Availability depends on the media source and Windows session state.

**Dependency installation fails**
- Verify your Python version and that the virtual environment is active.
- Upgrade pip and retry.
- Windows-specific packages are conditionally installed only on Windows, as defined in requirements.txt.

## Live web demo

The [GitHub Pages demo](https://sa1dsa1dsa1d.github.io/oneless-team/) is a browser-based visual showcase.

- Visualizations animate using synthetic data.
- It does not capture microphone or system audio.
- It does not play audio files or control a real media player.
- The browser demo is separate from the native Python desktop application.

## Releases and downloadable artifacts

Check the [GitHub Releases page](https://github.com/sa1dsa1dsa1dsa1d/oneless-team/releases) for versioned release notes and downloadable files.

A complete release should identify its version tag and include, where available:

1. **Source code** — GitHub-generated ZIP and TAR.GZ archives for the tagged source.
2. **Windows executable** — a tested .exe build, if one has actually been produced.
3. **Checksums** — SHA-256 hashes for every manually uploaded binary.
4. **Release notes** — changes, known issues, compatibility, and upgrade instructions.
5. **Build information** — the exact Python version and dependency set used for validation.

Do not label an untested build as stable. Never upload account files, OAuth tokens, local settings, or personal data. The tracked project currently includes Python source, requirements, website/demo assets, a preview image, and the MIT license. A prebuilt Windows executable is not currently included.

## Contributing

1. Fork the repository and create a feature branch.
2. Keep changes focused and explain the user-visible impact.
3. Test on Windows when changing audio capture, media sessions, or Windows APIs.
4. Test demo mode when changing visualization or interface code.
5. Do not commit credentials, local settings, generated caches, or build outputs.
6. Open a pull request with a concise description, test steps, and screenshots when relevant.

## License

This project is distributed under the MIT License. See [LICENSE.mit](LICENSE.mit).

## Team

| Role | Contributor |
|---|---|
| Team lead | [sa1d](https://github.com/sa1dsa1dsa1d) |
| Developer | [sa1d](https://github.com/sa1dsa1dsa1d) |

---

## Русская версия

# BLACKBONE — Audio Visualizer

**BLACKBONE** — модульный настольный аудиовизуализатор на Python. Приложение получает аудиосигнал, анализирует его и отображает в наборе синхронных визуальных модулей. Проект развивается командой **oneless**.

<p align="center">
  <img src="preview.webp" alt="BLACKBONE — waveform, spectrogram, spectrum, oscilloscope and player" width="100%">
</p>

<p align="center">
  <a href="https://sa1dsa1dsa1dsa1d.github.io/oneless-team/">Сайт и подробная документация</a> ·
  <a href="https://github.com/sa1dsa1dsa1dsa1d/oneless-team">Исходный код</a> ·
  <a href="Blackbone-realese.py">Скачать Blackbone-realese.py</a>
</p>

---

## Содержание

- [Возможности](#возможности)
- [Состояние функций](#состояние-функций)
- [Системные требования](#системные-требования)
- [Установка](#установка)
- [Запуск](#запуск)
- [Модули визуализации](#модули-визуализации)
- [Управление](#управление)
- [Настройки и файлы данных](#настройки-и-файлы-данных)
- [Аудиозахват и совместимость](#аудиозахват-и-совместимость)
- [Музыкальный плеер и интеграции](#музыкальный-плеер-и-интеграции)
- [Сборка приложения](#сборка-приложения)
- [Известные ограничения](#известные-ограничения)
- [Команда](#команда)

## Возможности

- Анализ системного звука в реальном времени через WASAPI Loopback на Windows.
- Демонстрационный генератор сигнала для проверки приложения без аудиовхода.
- Десять независимых модулей визуализации и анализа.
- Спектральный анализ FFT, спектрограмма, осциллограф и waveform.
- Измерение громкости с K-weighting, стереометр и определение высоты тона.
- Встроенный медиаплеерный модуль на основе Windows media session API.
- Несколько цветовых тем и вариантов раскладки.
- Перестановка, изменение размеров, сворачивание и настройка модулей.
- Настраиваемые горячие клавиши и сохранение конфигурации.
- Создание скриншотов окна приложения.

## Состояние функций

Статусы ниже описывают наличие соответствующей логики в текущем исходном коде. Они не означают, что каждая функция проверена на всех устройствах и со всеми сторонними приложениями.

| Возможность | Состояние | Примечание |
|---|---|---|
| Десять визуальных модулей | Реализовано | Waveform, Spectrogram, Spectrum, Oscilloscope, Stereometer, Loudness, Tone, VU Meter, Cube, Player |
| WASAPI Loopback | Реализовано для Windows | Требуется доступное WASAPI-устройство и PyAudioWPatch |
| Demo signal | Реализовано | Запуск через `--demo` |
| Темы и раскладки | Реализовано | Violet, Light, Mint, Amber, Black; Auto, Row, Grid 2, Grid 3 |
| Настройка модулей | Реализовано | Видимость, порядок, размеры и параметры модулей |
| Сохранение конфигурации | Реализовано | JSON-файл рядом со скриптом |
| Медиасессии Windows | Частично, зависит от источника | Приложение-источник должно публиковать SMTC-данные |
| Обложки и текст песни | Зависит от источника | Данные могут отсутствовать или быть неполными |
| Лайки Spotify / SoundCloud / Яндекс Музыки | Требует настройки | Нужны токены, API-доступ и дополнительные настройки |
| Захват системного звука на Linux/macOS | Не реализовано | Текущая реализация аудиозахвата использует WASAPI |
| Готовые установщики и подписанные сборки | Не предоставляются | Запуск выполняется из исходного кода или самостоятельной сборкой |

## Системные требования

### Основная конфигурация

- Windows 10 или Windows 11.
- Python 3.10 или новее.
- Устройство вывода звука, доступное через Windows Audio / WASAPI.
- Доступ к установке Python-пакетов через `pip`.

### Основные зависимости

Файл [`requirements.txt`](requirements.txt) содержит зависимости проекта:

| Пакет | Назначение |
|---|---|
| `numpy` | Массивы, цифровая обработка сигнала и FFT |
| `pygame-ce` | Окно приложения, графика, ввод и анимация |
| `pyaudiowpatch` | WASAPI Loopback-захват на Windows |
| `requests` | HTTP-запросы к API музыкальных сервисов |
| `winrt-*` | Доступ к Windows Media Session API для медиаплеера |

Дополнительные, необязательные пакеты:

| Пакет | Для чего нужен |
|---|---|
| `pycaw` | Дополнительное управление системной громкостью Windows |
| `yandex-music` | Интеграция избранного с Яндекс Музыкой |

## Установка

Открой терминал в папке, где должен находиться проект.

### 1. Клонирование репозитория

```bash
git clone https://github.com/sa1dsa1dsa1dsa1d/oneless-team.git
cd oneless-team
```

### 2. Создание виртуального окружения (рекомендуется)

Windows PowerShell:

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
```

Если PowerShell запрещает запуск скрипта активации, можно использовать командную строку:

```bat
.venv\Scripts\activate.bat
```

### 3. Установка зависимостей

```bash
python -m pip install --upgrade pip
pip install -r requirements.txt
```

Если установка `pyaudiowpatch` завершается ошибкой, проверь версию Python и наличие совместимого пакета для используемой версии Windows/Python. Без этого пакета приложение может открыться, но системный WASAPI Loopback-захват будет недоступен.

## Запуск

Обычный режим:

```bash
python Blackbone-realese.py
```

Демонстрационный режим без реального аудиовхода:

```bash
python Blackbone-realese.py --demo
```

Режим `--demo` полезен для проверки интерфейса и визуальных модулей, когда нет подходящего Loopback-устройства или не играет музыка.

## Модули визуализации

В приложении зарегистрировано десять модулей:

1. **Waveform** — временная форма аудиосигнала. В настройках доступен выбор дополнительного отображения истории/оверлея.
2. **Spectrogram** — спектрограмма с историей изменения частот во времени.
3. **Spectrum** — спектральное представление частот. В приложении также предусмотрена настройка эталонного спектра.
4. **Oscilloscope** — осциллографическое отображение формы сигнала с настройками модуля.
5. **Stereometer** — визуализация стереосигнала и его пространственного распределения.
6. **Loudness** — измерительный модуль громкости. В коде присутствуют K-weighting и накопление истории измерений; отображение использует шкалу LUFS.
7. **Tone** — определение музыкальной ноты и отклонения высоты тона.
8. **VU Meter** — индикатор уровня сигнала.
9. **Cube** — трёхмерная геометрическая визуализация, параметры внешнего вида настраиваются.
10. **Player** — медиасессия, сведения о треке и доступные команды управления воспроизведением.

Модули можно включать и выключать, перемещать, менять их размеры и открывать контекстные настройки правой кнопкой мыши.

## Управление

Стандартные назначения клавиш берутся из `BINDS` в исходном коде и могут быть изменены в интерфейсе.

| Клавиша | Действие |
|---|---|
| `F1` | Справка |
| `M` | Главное меню |
| `Space` | Заморозка / продолжение визуализации |
| `R` | Сброс измерителей |
| `T` | Переключение темы |
| `L` | Переключение раскладки |
| `P` | Сохранение скриншота |
| `A` | Эталон спектра |
| `↑` | Закрепить модуль сверху |
| `↓` | Закрепить модуль снизу |
| `Q` | Выход |
| `Esc` | Закрыть панель или выйти из приложения |
| `1`–`0` | Переключение видимости соответствующих модулей |

Горячие клавиши плеера по умолчанию:

| Клавиша | Действие |
|---|---|
| `K` | Воспроизведение / пауза |
| `J` | Предыдущий трек |
| `;` | Следующий трек |
| `,` / `.` | Перемотка назад / вперёд на 5 секунд |
| `O` | Повтор трека |
| `F` | Добавить / убрать из избранного |
| `Y` | Показать / скрыть текст песни |
| `=` / `-` | Увеличить / уменьшить громкость |

Управление мышью:

- Правая кнопка по модулю — открыть параметры модуля.
- Колесо мыши — изменить параметр под курсором (например, скорость, усиление или громкость, в зависимости от модуля).
- Перетаскивание разделителя — изменить размер панели.
- Перетаскивание заголовка — изменить порядок модулей.
- Двойной щелчок по модулю — развернуть или восстановить модуль.

## Настройки и файлы данных

Файлы создаются рядом с `Blackbone-realese.py`:

| Файл / папка | Назначение |
|---|---|
| `blackbone_settings.json` | Тема, раскладка, FPS, масштаб, прозрачность, аудиоустройство, порядок и видимость модулей, горячие клавиши |
| `blackbone_accounts.json` | Токены и OAuth-данные подключённых сервисов, если они настроены |
| `blackbone_favorites.json` | Локальный список избранных треков |
| `screenshots/` | Скриншоты, сохранённые из приложения |

Не публикуй `blackbone_accounts.json`: в нём могут находиться секретные токены и идентификаторы приложений. Файл намеренно не включён в репозиторий.

## Аудиозахват и совместимость

### Windows

Основной путь захвата использует PyAudioWPatch и WASAPI Loopback. Приложение получает список loopback-устройств, пытается сопоставить устройство с текущим системным выходом и открывает подходящий источник. В меню можно выбрать другое доступное устройство или Demo signal.

Если графики не реагируют на звук:

1. Проверь, что музыка действительно воспроизводится.
2. Убедись, что выбран правильный выход Windows.
3. Проверь доступность WASAPI Loopback-устройства.
4. Убедись, что `pyaudiowpatch` установлен в активное виртуальное окружение.
5. Проверь, не использует ли приложение-источник эксклюзивный аудиорежим/ASIO.
6. Для проверки интерфейса запусти `python Blackbone-realese.py --demo`.

### Linux и macOS

Текущая реализация использует Windows-специфичный WASAPI Loopback и Windows Media Session API. Отдельные backend-реализации для PulseAudio/PipeWire или macOS Audio не включены. Поэтому полноценная работа захвата системного звука и медиаплеера на Linux/macOS не поддерживается текущей версией.

## Музыкальный плеер и интеграции

Модуль Player использует Windows Global System Media Transport Controls (SMTC). Он может получать название трека, исполнителя, обложку, состояние воспроизведения и доступные команды от приложений, которые публикуют медиасессию Windows.

Фактические данные и команды зависят от источника. Некоторые браузеры и музыкальные приложения могут не предоставлять текст песни, обложку, перемотку или все кнопки управления.

### Spotify и SoundCloud

В коде предусмотрены OAuth-процедуры для интеграций избранного. Для их работы нужно создать приложение в кабинете соответствующего сервиса, указать client ID и заполнить поддерживаемые поля в `blackbone_accounts.json`. Доступность API зависит от правил сервиса, scopes и статуса приложения.

### Яндекс Музыка

Для интеграции требуется токен Яндекс Музыки и пакет:

```bash
pip install yandex-music
```

Добавь токен в раздел `yandex` файла `blackbone_accounts.json`. Не передавай этот файл другим людям и не коммить его в Git.

### Дополнительная системная громкость

Для использования необязательного backend Pycaw:

```bash
pip install pycaw
```

Если дополнительный пакет не установлен или аудиоустройство не предоставляет нужный интерфейс, соответствующая функция может быть недоступна.

## Сборка приложения

В репозитории хранится исходный Python-файл. Готовый `.exe` или установщик не поставляется.

Для самостоятельной сборки на Windows можно использовать PyInstaller:

```bash
pip install pyinstaller
pyinstaller --noconsole --onefile --name BLACKBONE Blackbone-realese.py
```

Результат сборки появится в `dist/`. Это базовая команда сборки: при упаковке WinRT-компонентов, ресурсов или дополнительных интеграций может потребоваться отдельная настройка PyInstaller. Сборку Windows следует выполнять на Windows.

## Известные ограничения

- Нативный захват системного звука реализован для Windows через WASAPI; Linux/macOS backend отсутствует.
- Доступность медиаданных и кнопок управления зависит от SMTC и приложения-источника.
- Интеграции Spotify, SoundCloud и Яндекс Музыки требуют собственных учётных данных и могут зависеть от изменений внешних API.
- Для части функций плеера нужны дополнительные необязательные пакеты.
- В репозитории нет готового установщика и официально подписанного бинарного релиза.
- Поведение аудиоустройств, задержка и стабильность захвата зависят от драйверов и конфигурации Windows.

## Команда

| Роль | Участник |
|---|---|
| Тимлид | [sa1d](https://github.com/sa1dsa1dsa1dsa1d) |
| Разработчик / кодер | [sa1d](https://github.com/sa1dsa1dsa1dsa1d) |

## Лицензия

См. [`LICENSE.mit`](LICENSE.mit).

## Веб-демонстрация: визуальный режим без звука

На GitHub Pages размещена отдельная визуальная лаборатория из десяти модулей: Waveform, Spectrogram, Spectrum, Oscilloscope, Stereometer, Loudness, VU Meter, Tone, Cube и Player.

- Все графики в браузере анимируются на синтетических математических данных.
- Это демонстрация внешнего вида и принципа визуализации, а не измерение реального аудиосигнала.
- Сайт не запрашивает доступ к микрофону или системному звуку.
- На странице нет воспроизведения звука, загрузки аудиофайлов или управления медиаплеером.
- Player представлен только как визуальный макет интерфейса без кнопок воспроизведения.
- Браузерная демонстрация независима от Python-приложения. Для реального WASAPI-захвата по-прежнему используется локальный запуск `Blackbone-realese.py` в Windows.
