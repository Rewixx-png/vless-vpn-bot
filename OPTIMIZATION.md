# Оптимизация и производительность

Этот файл описывает текущие принципы производительности проекта и как безопасно тюнить систему под нагрузку.

## Текущий профиль производительности

### 1) Разделение сервисов и лимиты подпроцессов

- Проверки прокси вынесены в `CheckerSVC` (`utils/checker/service.py`).
- Telegram-бот (`VPN_Bot`) не выполняет тяжелые сетевые проверки напрямую.
- Фоновые операции работают через Celery (`VPN_Worker`, `VPN_Worker_Low`, `VPN_Beat`).
- В `CheckerSVC` работает семафор на параллельные `xray` (`CHECKER_SETTINGS["max_concurrent"]`) и `sing-box` (`CHECKER_SETTINGS["singbox_max_parallel"]`).
- Для каждого подпроцесса `xray`/`sing-box` выставляются `GOMAXPROCS=1`, `GOMEMLIMIT=48MiB`, `GOGC=50`, чтобы Go-рантайм не раздувал RAM.
- В `ecosystem.config.js` и `docker-compose.yml` включены `PYTHONOPTIMIZE=1`, `PYTHONDONTWRITEBYTECODE=1`, `MALLOC_ARENA_MAX=2`.

### 2) Оптимизация памяти и CPU

- **Потоковая обработка источников в коллекторе**: `SubscriptionCollector` извлекает ссылки из каждого источника по отдельности (с лимитом `max_source_bytes`) и сразу освобождает исходный текст вместо склейки всех ответов в одну гигантскую строку в RAM.
- **Без накопления результатов в памяти**: коллектор работает с `collect_results=False` в `CpuAdaptiveProcessor` и не хранит десятки тысяч промежуточных словарей.
- **Один `aiohttp.ClientSession` на проверку**: `CheckerSVC` переиспользует одну SOCKS5-сессию на все этапы проверки одного конфига, а проверки AI и No-Ads идут параллельно.
- **Честный `skip_speed=True`**: когда быстрый тест скорости не нужен (сборщик, stability), лишняя загрузка 5 MB через Cloudflare не запускается.
- **Экономный пул PostgreSQL**: `DATABASE_SETTINGS["pool_size"] = 5` и `max_overflow = 5` на процесс вместо 30+20, плюс батч-апдейты режутся чанками по `batch_chunk_size` и используют индекс `md5(vless_key)`.
- **Кэширование топиков в `Reporter`**: ID форум-топиков кэшируются в памяти без лишних запросов в БД на каждое действие.
- **Умеренный Celery Beat**: коллектор по умолчанию раз в 30 минут (`1800s`), stability раз в час (`3600s`), `user_probe` раз в 6 часов (`21600s`).

### 3) Единая точка настройки — `settings.py`

Все операционные лимиты, таймауты, интервалы, списки источников и пороги вынесены в `settings.py`:

- `FIXED_SOURCE_URLS` — список источников подписок.
- `COLLECTOR_SETTINGS` — размер батча, воркеры, целевые CPU/RAM, лимит размера файла, джиттер, `allow_custom_sources`.
- `CHECKER_SETTINGS` — семафоры `xray`/`sing-box`, пути к бинарникам, `GOMEMLIMIT`/`GOGC`, URL проверок, TTL кэшей.
- `PROXY_POOL_SETTINGS` — параметры пула RU-прокси и лимиты кэша.
- `GEOIP_SETTINGS` — URL и путь MMDB, лимиты параллельности.
- `STABILITY_SETTINGS` и `RECHECK_SETTINGS` — лимиты воркеров, джиттер и пороги скорости.
- `SUBSCRIPTION_SETTINGS` — пороги деактивации/удаления, TTL кэшей, параметры выдачи.
- `TG_PROXY_SETTINGS` — источники и лимиты проверки Telegram-прокси (`include_socks5=False` по умолчанию).
- `DATABASE_SETTINGS` — размер пула соединений и чанков батч-обновлений.
- `WORKER_SETTINGS` и `BEAT_SCHEDULE` — политика Celery и расписание периодических задач.
- `RU_CHECK_SETTINGS` — бесплатная 24/7 проверка доступности конфигов из РФ через ноды `check-host.net` (`ru1..ru5`) без RU VPS и Termux.
- `BOT_SETTINGS` — троттлинг, дайджест, логирование действий, лимит частоты error-алертов.
- `RU_PROXY_MONITOR_SETTINGS` — хост/порты и интервал мониторинга туннеля.

## Практический тюнинг

- **Слабый VPS (1–2 vCPU / 1–2 GB RAM):** уменьшите `CHECKER_SETTINGS["max_concurrent"]` до `8–10`, `COLLECTOR_SETTINGS["max_workers"]` до `12–16` и `COLLECTOR_SETTINGS["max_links_per_batch"]` до `5000`.
- **Мощный сервер (4+ vCPU / 4+ GB RAM):** можно поднять `CHECKER_SETTINGS["max_concurrent"]` до `24–32` и `COLLECTOR_SETTINGS["max_workers"]` до `32–48`.

## Минимальный чек после изменения тюнинга

```bash
pm2 restart ecosystem.config.js --update-env
pm2 list
```
