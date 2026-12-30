# Media-Dedup — Локальный офлайн-поиск дубликатов видео и медиа (`v2.1.0`)

[![CI, Linux Portable Build & Zero-PII Gate](https://github.com/vlastelinn-bit/media-dedup/actions/workflows/ci.yml/badge.svg)](https://github.com/vlastelinn-bit/media-dedup/actions/workflows/ci.yml)
[![Latest Release](https://img.shields.io/github/v/release/vlastelinn-bit/media-dedup?color=2ea043&label=release)](https://github.com/vlastelinn-bit/media-dedup/releases/latest)
[![Loopback Only](https://img.shields.io/badge/network-127.0.0.1%20loopback%20only-success)](SECURITY_AND_TRUST.md)
[![SSD Friendly](https://img.shields.io/badge/SSD%20TBW-0%20byte%20thumb%20writes-0ea5e9)](SECURITY_AND_TRUST.md)
[![OS](https://img.shields.io/badge/OS-Windows%20x64%20%7C%20Linux%20x64%20%7C%20Web-informational)](https://github.com/vlastelinn-bit/media-dedup/releases/latest)
[![UI Languages](https://img.shields.io/badge/i18n-EN%20%7C%20RU%20%7C%20%E4%B8%AD%E6%96%87-blue)](src/media_dedup/web/static/i18n.js)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

**Язык / Language:** [English (`README.md`)](README.md) | **Русский** | [简体中文 (`README.zh-CN.md`)](README.zh-CN.md)

Находите пережатые, подрезанные по времени, с чёрными полосами, водяными знаками и вшитые в длинные нарезки дубликаты видео на одном или нескольких дисках — **100% офлайн**, **0 байт записи миниатюр на SSD** и **нулевой риск случайно удалить единственный оригинал**.

![Media-Dedup v2.1 — Синхронное сравнение дубликатов 2-Up и живой 4-этапный кокпит сканирования](docs/assets/hero-workspace.svg)

- **Двухступенчатый движок (pHash + FAISS + ONNX ИИ):** автоматически обрезает чёрные рамки, считает 64-битные перцептивные DCT-хэши на 2 FPS, мгновенно ищет кандидатов в **FAISS** с синхронизацией сдвига по времени и проверяет спорные пары встроенной офлайн-нейросетью **`MobileNetV2` ONNX** (DirectML GPU на Windows / CPU на любой ОС).
- **Человеческий кокпит сканирования без зависания на 99%:** 4 честных этапа, живой расчёт **оставшегося времени (ETA)**, скорость, текущий файл, кнопки **`⏸ Пауза / ▶ Продолжить`** и **`🌙 Тихий режим (2 потока, не тормозить ПК)`**, индикация `%` на панели задач и **живая подгрузка первых найденных дубликатов прямо во время скана**.
- **Переносимые проекты `.mddp` и живой интерфейс `EN / RU / 中文`:** все хэши кадров, черновые галочки, выбранные эталоны, партии карантина, LIFO-история отката и перепривязка буквы внешнего USB-диска хранятся в одном файле `.mddp`.

---

## Выберите удобную версию (3 варианта запуска)

| Версия | Кому подходит | Как запустить |
| --- | --- | --- |
| **1. Windows x64 Portable** ([Скачать `.zip` в Releases](https://github.com/vlastelinn-bit/media-dedup/releases/latest)) | Обычный запуск на Windows 10/11 (**не требует установки Python**) | Распакуйте в любую папку → двойной клик по **`MediaDedup.exe`**. Открывает отдельное окно приложения и при закрытии оставляет `0` фоновых процессов. |
| **2. Linux x64 Portable** ([Скачать `.tar.gz` в Releases](https://github.com/vlastelinn-bit/media-dedup/releases/latest)) | Готовая автономная сборка для Linux x64 (**0 лишних пакетов в системе**) | `tar -xzf MediaDedup-*-Linux-x64-Portable.tar.gz && ./MediaDedup-Linux-x64-Portable/MediaDedup.sh` (собрана и проверена автотестами на Ubuntu-ВМ, интегрирована с корзиной `~/.local/share/Trash`). |
| **3. Web / Source Edition** (этот Git-репозиторий) | Запуск прямо в обычной вкладке любого браузера, для разработчиков или macOS | Windows: **`run_web.bat`** · Linux / macOS: **`./run_web.sh`** → открывает `http://127.0.0.1:8765` в вашем браузере. |

---

## Гарантии безопасности и бережного отношения к SSD

| Гарантия | Как обеспечена технически |
| --- | --- |
| **Никакого прямого удаления из исходных папок** | Исходные папки защищены `ReadOnlySourceError` (`src/media_dedup/safety.py`). Очистка работает только через обратимый карантин `_MediaDedup_Quarantine`, а правило **≥ 1 Эталона** запрещает убрать все копии кластера. |
| **Защита от потери звука и качества** | Автовыбор Эталона в первую очередь сохраняет файл **со звуковой дорожкой** (не даст удалить ролик со звуком ради немого рипа!), чистым именем, большей длиной и активным разрешением. |
| **0 байт лишнего износа SSD (TBW)** | Миниатюры и стоп-кадры генерируются на лету в оперативной памяти (`BytesIO`) без записи JPEG/PNG на диск, а по-томный карантин переносит файлы за `<1 мс` через `os.replace` без копирования гигабайт. |
| **Системная Корзина ОС и откат LIFO Undo** | Любой шаг откатывается в 1 клик в шторке **«🕘 История»**, а проверенные партии карантина отправляются в **Корзину Windows** или **Linux FreeDesktop Trash**. |
| **Строгий `127.0.0.1` и 100% офлайн** | Сервер слушает только `127.0.0.1` с защитой `CSRF` / `Host` / `Origin` и не отправляет ни одного байта в сеть (`SECURITY_AND_TRUST.md`). |

---

## Быстрый старт из исходников (Web-версия в браузере)

**Windows (PowerShell / CMD):**
```powershell
git clone https://github.com/vlastelinn-bit/media-dedup.git
cd media-dedup
.\run_web.bat
```

**Linux / macOS:**
```bash
git clone https://github.com/vlastelinn-bit/media-dedup.git
cd media-dedup
chmod +x run_web.sh && ./run_web.sh
```

Или откройте папку проекта в любом ИИ-ассистенте (Antigravity, Claude Code, Cursor, VS Code + Copilot) и скажите:
> **«Прочитай `LLM_BOOTSTRAP_PROMPT.md` и помоги мне запустить Media-Dedup»**.

---

## Родственный проект

Ищете локальную панель управления без внешних зависимостей и набор плагинов экономии токенов для ИИ-агентов? Посмотрите **[Harness Panel (`vlastelinn-bit/harness-panel`)](https://github.com/vlastelinn-bit/harness-panel)**.
