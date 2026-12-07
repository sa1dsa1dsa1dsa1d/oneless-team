# BLACKBONE — Audio Visualizer

<!-- README-I18N:START -->
**English** | [Русский](./README.ru.md)
<!-- README-I18N:END -->

[![CI](https://github.com/sa1dsa1dsa1dsa1d/oneless-team/actions/workflows/ci.yml/badge.svg)](https://github.com/sa1dsa1dsa1dsa1d/oneless-team/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE.mit)
[![Python](https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![Platform](https://img.shields.io/badge/Platform-Windows-0078D6?logo=windows&logoColor=white)](https://www.microsoft.com/windows)

**BLACKBONE** is a modular Python desktop audio visualizer developed by the **oneless** team. It captures system audio, analyzes the signal, and presents it through synchronized visualization modules.

<p align="center">
  <img src="preview.webp" alt="BLACKBONE audio visualizer preview" width="100%">
</p>

<p align="center">
  <strong>Real-time desktop audio visualization for Windows.</strong><br>
  <a href="https://sa1dsa1dsa1d.github.io/oneless-team/">Live demo</a> ·
  <a href="https://github.com/sa1dsa1dsa1dsa1d/oneless-team/releases">Releases</a> ·
  <a href="app/Blackbone.py">Source entry point</a>
</p>

**Languages:** English | [Русский](README.ru.md)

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
python app/Blackbone.py
```

Start demo mode without live audio input:

```bash
python app/Blackbone.py --demo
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

The application stores local data in the `app/` directory next to the Python script:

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
pyinstaller --noconsole --onefile --name BLACKBONE app/Blackbone.py
```

The output is placed in dist/. This is a starting point, not a verified production packaging recipe. WinRT components, resources, and optional integrations may require additional PyInstaller configuration. Build Windows binaries on Windows and test the resulting artifact on a clean Windows environment before distributing it.

## Troubleshooting

**No visual response to system audio**
1. Confirm that audio is playing through the expected Windows output device.
2. Check that the selected WASAPI Loopback device matches that output.
3. Confirm that pyaudiowpatch is installed in the active Python environment.
4. Check whether the source application uses an exclusive audio mode or ASIO path.
5. Run python app/Blackbone.py --demo to distinguish capture problems from UI problems.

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

## AI-assisted development

BLACKBONE is developed with a **vibe-coding / AI-assisted workflow**:

- **ChatGPT (GPT-6)** — visual direction, interface concept, and documentation presentation.
- **Claude** — AI coding assistant supporting code implementation.

AI tools are part of the development workflow; project decisions, integration, and validation are handled by the project team.

## Team

| Role | Contributor |
|---|---|
| Team lead | [sa1d](https://github.com/sa1dsa1dsa1d) |
| Project developer | [sa1d](https://github.com/sa1dsa1dsa1d) |
| AI coding assistant | Claude |

---
