# turing-feeder

[简体中文](README.md) | [English](README.en.md) | **Русский**

Отдельный сервис периодического обновления `X-Device-Token` (`v3:...`) на базе Docker + Wine64, выделенный из `workbuddy2api-pure` (ранее `codebuddy-cli-proxy`).

Этот репозиторий **не содержит** проприетарных SDK, `node.exe` или файлов среды выполнения Wine и не подделывает токены; при запуске необходимо самостоятельно смонтировать официальный SDK `win32-x64`.

## Структура каталогов

```text
turing-feeder/
├── Dockerfile                    # debian:bookworm-slim + wine64 + python3
├── gen-token.cjs                 # Вызов официального TuringShield SDK для генерации токена (одна строка v3:...)
├── refresh.sh                    # Основной цикл обновления (один / несколько WINEPREFIX + опциональный HTTP-сервер)
├── http_server.py                # Многопрофильный HTTP-сервер без зависимостей (/health, /tokens, /token, /token/<profile>)
├── docker-compose.yml            # Режим вывода в один файл
├── docker-compose.http-multi.yml # Многопрофильный HTTP-режим в одном контейнере
├── .env.example                  # Шаблон переменных окружения
├── multi/
│   ├── docker-compose.multi.yml  # Режим изоляции в нескольких контейнерах
│   ├── refresh-multi.sh          # Скрипт обновления для нескольких контейнеров
│   └── README.md                 # Описание изоляции и замеренные границы (на китайском)
└── scripts/
    └── generate.cjs              # Скрипт прямого запуска на Mac/Windows (поддерживает --out / --push)
```

## 1. Подготовка проприетарных зависимостей

Поместите следующие файлы в `./vendor/` (уже исключено в `.gitignore` — никогда не коммитьте их в репозиторий):

- `./vendor/node.exe`: сборка Node.js `v22.21.1` для Windows x64
- `./vendor/turing-sdk/`: каталог `vendor/turing/win32-x64/` из официального `@tencent-ai/codebuddy-code` (с `turing_sdk.node` и `TuringShieldSDK.dll`)

## 2. Режимы работы

### Режим A: вывод в один файл

```bash
mkdir -p ./turing-token ./vendor
docker compose up -d --build
docker logs -f turing-feeder
```

Каждые **300 секунд** атомарно записывает `./turing-token/device-token.txt` (через временный файл + `mv -f`; потребителю рекомендуется монтировать весь каталог, а не отдельный файл, чтобы избежать отрыва inode).

### Режим B: многопрофильный HTTP-сервис в одном контейнере

```bash
cp .env.example .env
# Отредактируйте .env и задайте FEEDER_API_KEY
mkdir -p ./turing-token ./wine-profiles ./vendor
FEEDER_API_KEY=ваш-случайный-ключ docker compose -f docker-compose.http-multi.yml up -d --build
```

По умолчанию слушает `127.0.0.1:18790` (для публикации в интернет рекомендуется поставить впереди HTTPS-реверс-прокси Nginx/OpenResty):

- `GET /health`: проверка состояния и готовности профилей (без авторизации, без текста токена)
- `GET /tokens`: список статусов профилей (требуется авторизация, без текста токена)
- `GET /report`: отчёт самопроверки оборудования и изоляции профилей Wine (требуется авторизация, поддерживает `?format=json|md`, `?probe_ip=1`, без текста токена)
- `GET /token`: токен профиля по умолчанию или первого доступного (требуется авторизация)
- `GET /token/<profile>`: токен указанного профиля (требуется авторизация; добавьте `?format=text` для обычного текста)

Отчёт можно также сгенерировать или сравнить через CLI:

```bash
python3 hardware_report.py --format md --probe-ip
python3 hardware_report.py --compare report-a.json report-b.json --format md
```

Авторизация принимает любой из заголовков:

- `Authorization: Bearer <FEEDER_API_KEY>`
- `X-Feeder-Key: <FEEDER_API_KEY>`

### Режим C: изоляция в нескольких контейнерах

См. [multi/README.md](./multi/README.md) (на китайском).

### Режим D: прямой запуск на Mac / Windows или удалённая отправка

```bash
node scripts/generate.cjs \
  --sdk /path/to/turing-sdk \
  --client cli \
  --out ./device-token.txt

# Или отправьте на административный эндпоинт шлюза
node scripts/generate.cjs \
  --sdk /path/to/turing-sdk \
  --push http://<host>:20600 \
  --api-key <key>
```

Поддерживаемые пресеты `--client`: `cli` (по умолчанию, CN `109137`), `workbuddy` (CN `109144`), `vscode` (CN `109137`).

## 3. Основные переменные окружения

| Переменная | По умолчанию | Описание |
| --- | --- | --- |
| `REFRESH_INTERVAL_SECONDS` | `300` | Интервал обновления (сек.) |
| `TURING_CHANNEL_ID` | `109137` | Идентификатор канала SDK |
| `VENDOR_DIR` | `/opt/turing-vendor` | Каталог монтирования `node.exe` и `turing-sdk/` |
| `OUTPUT_DIR` | `/turing-token` | Корневой каталог вывода токенов |
| `OUTPUT_FILE` | `$OUTPUT_DIR/device-token.txt` | Путь к выходному файлу в однопрофильном режиме |
| `WINE_PROFILES` | пусто | Список профилей через запятую; включает многопрофильный режим |
| `WINE_PROFILES_DIR` | `/wine-profiles` | Корневой каталог `WINEPREFIX` в многопрофильном режиме |
| `FEEDER_HTTP_PORT` | пусто | Если задано, запускает встроенный `http_server.py` |
| `FEEDER_HTTP_HOST` | `0.0.0.0` | Адрес прослушивания HTTP-сервера |
| `FEEDER_API_KEY` | пусто | Ключ авторизации для HTTP-эндпоинтов |

## 4. Предупреждения о рисках

- Аккаунты, уже отозванные из-за отсутствия токена или антифрода, не восстановятся автоматически после подстановки токена — потребуется повторный вход с реальным `X-Device-Token`.
- Запуск одного и того же SDK на одном хосте всё равно формирует один и тот же базовый отпечаток устройства; для крупных пулов аккаунтов разносите развёртывание по группам.
- Не допускайте утечки содержимого `device-token.txt`, `FEEDER_API_KEY` и проприетарных файлов `vendor/` в логах или публичных репозиториях.

## 5. Дополнительная документация

- [docs/workbuddy-protocol.md](docs/workbuddy-protocol.md) (на китайском): протокол CodeBuddy CLI `2.192.0` (WorkBuddy), белый список заголовков и спецификация TuringShield.
- [docs/ab-test-and-cli-notes.md](docs/ab-test-and-cli-notes.md) (на китайском): сверка исходников CodeBuddy CLI `2.192.0`, особенности профилей Wine, выводы A/B-теста привязки маршрутов и эксплуатационные ограничения (обезличено).
