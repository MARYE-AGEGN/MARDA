# MARDA (ማርዳ)

### **M**odular **A**I **R**easoning & **D**esktop **A**ssistant

**MARDA (ማርዳ)** is a privacy-first, desktop-integrated personal AI workspace built for Windows. It unifies intelligent reasoning, hands-free voice and vision, native desktop automation, omnichannel communications, customer support operations, productivity planning, and real-time security monitoring inside a single cohesive application.

---

## Overview

Modern workflows scatter tasks, messages, files, automation, and security alerts across dozens of disconnected apps. MARDA brings them together under one owner-controlled assistant that runs directly on your machine, keeps your data under your control, and requires explicit approval before taking consequential or external actions.

---

## Core Capabilities

### AI Agent & Memory
- Function-calling orchestration powered by Google Gemini with optional local LLM routing.
- Persistent conversation history, long-term memory, and structured tool-execution auditing.
- Context-aware AI writing assistance built directly into notes, messages, drafts, and planning forms.

### Hands-Free Voice & Vision
- Continuous voice interaction loop with utterance quality gating, interruption handling, and neural text-to-speech playback.
- Explicit camera capture and live multimodal frame inspection grounded in real visual input.
- Conversation audio/video export with synchronized subtitles for review or sharing.

### Desktop Control & Command Notch
- Interactive Windows desktop integration for launching/closing applications, managing windows, browser tab control, file access, and Bluetooth device management.
- Floating **Command Notch** with live system telemetry, weather, real-time media playback and synced lyrics, screen-time tracking, clipboard history, drop shelf, focus timers, and image utilities.
- Silent system-tray launch with optional automatic startup at Windows sign-in.

### Unified Communications & Customer Desk
- **Inbox & Desk:** Multi-account communication hub supporting Gmail, LinkedIn, Telegram (bot and optional personal account integration), WhatsApp Business Cloud API, Meta platforms, YouTube, Reddit, and X, alongside a multi-company omnichannel customer support and review desk with embeddable website intake.
- **Content & Growth:** AI-assisted drafting, multi-platform previewing, scheduled publishing with multi-format media attachments (audio, video, PDF/documents, images), website forwarding with HTML embeds and UTM tracking, analytics, insights, reporting, and owner-approved posting workflows.
- **AI Medical-Tech & Concept Video Studio:** Generates structured technical explainer storyboards, live 30 FPS biomedical & engineering animations, neural voiceover, burned-in `.srt` subtitles, MP4/WebM export, brand watermarks, and personal/company website attribution tracking.

### Productivity & Knowledge Workspace
- End-to-end workflow connecting Projects & Tasks, Daily & Weekly Planner, Calendar & Events, Reminders & Audio Alarms, Notifications, Research & Trends, and a full-text searchable Knowledge Library (SQLite FTS5).

### Privacy & Security Guard
- Continuous activity ledger covering Windows session sign-in/sign-out, lock/unlock events, opened applications, and social platform usage.
- **Away / Watch Mode** and configurable off-hours rules that capture compressed evidence screenshots *only* when suspicious activity triggers, accompanied by real-time alerts.
- Core file SHA-256 integrity verification, startup persistence monitoring, lightweight process inspection, Windows Defender and Firewall status reporting, and on-demand quick scans.
- Built-in secret redaction for logs, strict browser security headers, request origin validation, rate limiting, and prompt-injection screening for untrusted external inputs.

---

## Tech Stack & Architecture

| Layer | Technologies |
| --- | --- |
| **Backend** | Python 3.11+, FastAPI, Uvicorn, WebSockets, Pydantic |
| **Storage** | SQLite (WAL mode) with FTS5 full-text search and versioned SQL migrations |
| **AI & Media** | Google Gemini API, optional Ollama routing, `edge-tts`, SpeechRecognition, Pillow |
| **Frontend** | Strict-CSP HTML, CSS, and Vanilla JavaScript (zero third-party runtime CDN dependencies) |
| **Desktop & Security** | Native Win32/WinRT integration (`pywin32`, `ctypes`), OS-backed credential encryption |
| **Testing** | Pytest (unit and integration test suites) |

---

## Getting Started

### Prerequisites
- Windows 10 or Windows 11
- Python 3.11 or newer
- Git

### Installation

```powershell
# 1. Clone the repository
git clone https://github.com/MARYE-AGEGN/MARDA.git
cd MARDA

# 2. Install dependencies
python -m pip install -r requirements.txt

# 3. Configure environment variables
Copy-Item .env.example .env
```

Open `.env` and configure your preferred AI provider and API key (for example, `AI_PROVIDER=gemini` and `GEMINI_API_KEY`). Review optional settings in `.env.example` as needed.

### Running MARDA

Start the application using the bundled launcher script:

```powershell
.\start_marda.bat
```

Or launch directly with Python:

```powershell
python launch_marda.py
```

#### Optional Desktop Shortcut & Auto-Start
To create a Desktop shortcut and Start Menu entry (and configure silent background startup at login):

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install_desktop_shortcut.ps1
```

Auto-start behavior can also be toggled at any time inside **Desktop & System → Settings**.

---

## Running Tests

```powershell
python -m pytest
```

---

## Privacy & Security Design

- **Local-First Persistence:** Workspace data, activity logs, and media remain in your private system storage and are never transmitted except to services you explicitly configure and authorize.
- **Encrypted Credentials:** Platform tokens and API credentials are protected with OS-level encryption and never exposed to frontend scripts or logged in plain text.
- **Owner-Gated Actions:** External communications, publishing, and consequential desktop operations require explicit owner approval through the built-in permission broker.
- **Hardened Web Interface:** Served with a strict Content Security Policy, frame-ancestors protection, host and origin validation, rate limiting, and secret-redacting log filters.
- **Clean Repository Hygiene:** Environment files, databases, logs, session files, and evidence media are strictly excluded via `.gitignore`.

---

## License

This project is licensed under the MIT License — see the [LICENSE](LICENSE) file for details.
