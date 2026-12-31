# StreamAlertsBot (Python)

Telegram-бот, который следит за одним стримером на Twitch и присылает уведомление,
когда начинается стрим.

**Только стандартная библиотека Python 3.10+** — ни одной pip-зависимости.

## Что делает

- Раз в `pollIntervalSeconds` (по умолчанию 60 с, минимум 10) спрашивает Twitch:
  `POST gql.twitch.tv/gql` (без ключей) или `GET /helix/streams` (если заданы ключи).
- Если канал в эфире и id стрима новый — отправляет сообщение в Telegram
  (картинкой-превью с подписью, а если превью не отправилось — текстом).
- Повторно о том же стриме не пишет: сравнивает `stream id`, поэтому уведомление
  приходит один раз на эфир и снова — на новый эфир.
- Ошибки сети/API не роняют процесс: пишет в лог и повторяет попытку через 15 с.
- Токен Twitch (`client_credentials`, только в режиме `api`) кешируется и сам
  перевыпускается при 401.
- Если отправка в Telegram не удалась, состояние откатывается — уведомление
  повторится на следующем опросе.

## Установка Python

Уже установлен: **Python 3.13.17** (`%LOCALAPPDATA%\Programs\Python\Python313\python.exe`,
путь добавлен в `PATH` пользователя). В новых терминалах работает `python --version`.

Если нужно поставить на другой машине:

```powershell
winget install --id Python.Python.3.13 -e --scope user
```

## Настройка

### 1. Twitch

**Ключи не обязательны.** Есть два режима, бот выбирает их сам по конфигу:

| Режим | Когда включается | Что использует |
| --- | --- | --- |
| `web` (по умолчанию) | `clientId` и `clientSecret` пустые | публичный веб-API Twitch `gql.twitch.tv` — тот же запрос, что делает сам сайт twitch.tv |
| `api` | `clientId` и `clientSecret` заполнены | официальный Helix API + токен `client_credentials` |

В режиме `web` ничего регистрировать не нужно: достаточно указать ник канала в `twitch.login`.
Он неофициальный (Twitch может его поменять), поэтому при желании его легко переключить на
официальный API, просто вписав ключи.

Как получить ключи официального API (по желанию):

1. Включите 2FA в Twitch (Settings → Security and Privacy → Security).
2. Откройте https://dev.twitch.tv/console/apps → **Register Your Application**.
3. Name — любой, OAuth Redirect URL — `http://localhost`, Category — любая.
4. В приложении нажмите **New Secret** и скопируйте **Client ID** и **Client Secret**.

В `twitch.login` можно указать просто ник (`welovegames`) или ссылку
(`https://www.twitch.tv/welovegames`) — скрипт сам выделит ник в нижнем регистре.

### 2. Telegram-бот

Бота, который присылает уведомления, нужно один раз создать в Telegram — иначе его
негде «найти»: имя и токен выдаёт @BotFather именно вам.

1. Откройте Telegram → в поиске наберите **@BotFather** (у него синяя галочка) → `/newbot`.
2. BotFather спросит **имя** (любое, например `Stream Alerts`) и **username** — он обязан
   заканчиваться на `bot` (например `my_stream_alerts_bot`).
3. В ответ придёт токен вида `123456789:AA...` и ссылка `t.me/my_stream_alerts_bot`.
   Токен вставьте в `telegram.token`.
4. **Как найти бота потом:** в поиске Telegram введите его username
   (`@my_stream_alerts_bot`) или откройте ссылку `t.me/...`, которую дал BotFather —
   и добавьте в избранное, чтобы не искать каждый раз.
5. **Обязательно** откройте чат с ботом и нажмите **Start** (или отправьте `/start`).
   Пока вы этого не сделали, Telegram не разрешает боту писать вам первым
   (`Forbidden: bot can't initiate conversation with a user`).
6. Узнайте свой `chat_id`:
   - отправьте боту любое сообщение и выполните `python stream_alerts_bot.py --discover-chat`;
   - либо напишите @userinfobot / @getidsbot;
   - для канала/группы: добавьте бота админом, напишите сообщение и снова `--discover-chat`
     (id будет отрицательным, вида `-100...`).
7. Вставьте число в `telegram.chatId`.

### 3. Конфиг

```powershell
cd 'C:\Users\djeks\.cline\data\workspaces\chat\stream-alerts-bot-py'
Copy-Item config.example.json config.json
notepad config.json
```

```jsonc
{
  "twitch": {
    "clientId": "",            // пусто -> публичный веб-API без ключей
    "clientSecret": "",        // заполните оба, если нужен официальный Helix API
    "login": "welovegames"
  },
  "telegram": {
    "token": "123456789:AA...",
    "chatId": 123456789
  },
  "pollIntervalSeconds": 60,   // частота опроса, минимум 10
  "notifyOnEnd": false,        // писать ли, когда стрим закончился
  "useThumbnail": true,        // уведомление картинкой-превью
  "sendStartupMessage": false, // писать «бот запущен» при старте
  "proxyUrl": ""              // напр. "http://127.0.0.1:8080"
}
```

Вместо `config.json` всё можно задать переменными окружения (они имеют приоритет):
`TWITCH_CLIENT_ID`, `TWITCH_CLIENT_SECRET`, `TWITCH_LOGIN`, `TELEGRAM_BOT_TOKEN`,
`TELEGRAM_CHAT_ID`, `POLL_INTERVAL_SECONDS`, `NOTIFY_ON_END`, `USE_THUMBNAIL`,
`SEND_STARTUP_MESSAGE`, `PROXY_URL`. Если переменные заданы, бот при старте пишет
предупреждение, какие именно значения перекрывают конфиг.

## Запуск

```powershell
python stream_alerts_bot.py                 # постоянное отслеживание (Ctrl+C — выход)
python stream_alerts_bot.py --once          # один раз проверить статус канала
python stream_alerts_bot.py --test          # отправить тестовое сообщение в Telegram
python stream_alerts_bot.py --discover-chat # показать chat_id из последних апдейтов
python stream_alerts_bot.py --check         # один опрос для запуска по расписанию (см. ниже)
python stream_alerts_bot.py --help
python stream_alerts_bot.py --config D:\bots\config.json
```

## Прокси

Если на машине включён системный VPN, `proxyUrl` оставляйте пустым — бот ходит в
`api.telegram.org` напрямую, трафик пойдёт через VPN. Проверить доступность:

```powershell
python -c "import urllib.request,urllib.error
try:
    urllib.request.urlopen('https://api.telegram.org/bot123:FAKE/getMe', timeout=20)
except urllib.error.HTTPError as e:
    print('HTTP', e.code, e.read().decode()[:120])"
```

Ожидаемый ответ — `HTTP 401 Unauthorized` (значит соединение есть, просто токен
фиктивный).

Если VPN только браузерный или Telegram недоступен у провайдера — укажите `proxyUrl`
(`http://host:port` или с логином `http://user:pass@host:port`).
Через `urllib` работают HTTP/HTTPS-прокси; для `socks5://` нужен пакет PySocks
(`pip install pysocks`) — без него используйте локальный HTTP-прокси (например, у
VPN-клиента обычно есть локальный HTTP-порт).

## Тесты

```powershell
python -m unittest discover -s tests -v
```

Тесты поднимают локальный mock-сервер (`http.server`) и проверяют без реальных ключей:
разбор ответа Helix и публичного GQL Twitch, перевыпуск токена при 401, ошибку неверных
ключей, выбор режима `web`/`api`, тело запросов к Telegram, фолбэк с `sendPhoto` на текст,
разбор `getUpdates`, подсказки к ошибкам Bot API, экранирование HTML в сообщении, логику
дублей/окончания/отката, нормализацию и валидацию конфига, коды возврата CLI.

## Работа 24/7 без вашего ПК: GitHub Actions

Бот может работать в облаке GitHub по расписанию — ПК при этом может быть выключен.
Раз в 5 минут GitHub запускает `stream_alerts_bot.py --check`, тот опрашивает Twitch,
при новом эфире отправляет уведомление и сохраняет id эфира в `state.json` в репозитории
(чтобы не слать дубли). Из облака `api.telegram.org` доступен напрямую — VPN не нужен.

### Что нужно сделать один раз

1. Создайте **публичный** репозиторий на GitHub (например `stream-alerts-bot`).
   Публичный — потому что бесплатные минуты Actions без лимита только в публичных
   репозиториях (в приватных 2000 мин/мес, а опрос раз в 5 минут съедает ~4000 мин/мес;
   для приватного репозитория поменяйте cron на `*/15 * * * *` — тогда уложитесь).
2. Загрузите в него файлы из этой папки (`stream_alerts_bot.py`, `tests/`,
   `.github/workflows/stream-alerts.yml`). `config.json` в репозиторий не кладите —
   токены хранятся в секретах.
3. **Settings → Secrets and variables → Actions → New repository secret** — добавьте:
   - `TELEGRAM_BOT_TOKEN` — токен бота от @BotFather
   - `TELEGRAM_CHAT_ID` — ваш chat_id (число)
   - `TWITCH_LOGIN` — ник канала (`welovegames`)

   Необязательно: `TWITCH_CLIENT_ID` + `TWITCH_CLIENT_SECRET` (переключит на официальный
   Helix API) и переменная репозитория `NOTIFY_ON_END` = `1` (уведомлять об окончании).
4. **Settings → Actions → General → Workflow permissions** → выберите
   **Read and write permissions** → Save (иначе workflow не сможет коммитить `state.json`).
5. Вкладка **Actions** → слева **Stream alerts** → кнопка **Run workflow** — проверить
   вручную, не дожидаясь расписания.

### Что важно знать

- Уведомление приходит с задержкой до ~5–10 минут: GitHub не запускает cron чаще раза
  в 5 минут и может задерживать запуск при нагрузке.
- Если в репозитории 60 дней нет коммитов, GitHub **отключает** расписание — просто
  включите workflow обратно (или сделайте любой коммит). Пока стример стримит, бот сам
  коммитит `state.json` и расписание не отключается.
- Сообщения о сбоях видны в логе запуска на вкладке Actions.
- Запускать локальный `python stream_alerts_bot.py` при этом не нужно — иначе будут дубли.

## Автозапуск на ПК (Планировщик заданий Windows)

```powershell
$pythonw = "$env:LOCALAPPDATA\Programs\Python\Python313\pythonw.exe"
$script  = "C:\Users\djeks\.cline\data\workspaces\chat\stream-alerts-bot-py\stream_alerts_bot.py"
$action  = New-ScheduledTaskAction -Execute $pythonw -Argument "`"$script`"" -WorkingDirectory (Split-Path $script)
$trigger = New-ScheduledTaskTrigger -AtStartup
Register-ScheduledTask -TaskName "StreamAlertsBot" -Action $action -Trigger $trigger -RunLevel Limited
```

`pythonw.exe` запускает без консольного окна. Логи при этом не сохраняются — если они
нужны, используйте `python.exe` и перенаправление вывода в файл.

## Структура

| Файл | Назначение |
| --- | --- |
| `stream_alerts_bot.py` | весь бот: конфиг, Twitch, Telegram, логика уведомлений, режимы CLI |
| `config.example.json` | шаблон конфига |
| `tests/test_bot.py` | тесты с локальным mock-сервером |

