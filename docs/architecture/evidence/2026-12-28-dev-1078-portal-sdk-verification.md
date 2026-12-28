# Проверка DEV-1078 и регрессий DEV-1057 v1

Матрицы: [40 сценариев DEV-1078](https://linear.app/paveldik/issue/DEV-1078/podklyuchit-pilotnyj-python-sdk-portala-k-avtorizacii-scope-creep#comment-63fa3e3f), [120 исходных строк DEV-1057 v1](https://linear.app/paveldik/issue/DEV-1057/pererabotat-avtorizaciyu-scope-creep-guard-posle-podklyucheniya-python#comment-ca8b89bc).

- HTTP: `02cace6b97f4c9a1fd573c1ac06d58b8bd3f5b19` из PR №71.
- SDK: `2424c1a8b8574cbcda738dc22e7e29554bd78f5a` из PR №74 на базе `865eb8c763b46d8c1743f5a283fe078b5ec41050`. Исходники Scope и Portal без локального diff.
- Реальный Portal: `4801feb6dfec97883f1aae76bf16b69b83c82989`. Данные каждого запуска изолированы; локальные порты Scope web/API 3000/18001, Portal web/API 13100/18000, БД 15433/15432, тестовая почта 18025.
- Для v1/A08 разрешены оба тестовых origin. В каждом новом окружении заранее добавлен второй consumer с пустой областью продуктов для I05; во все остальные шаги он не вмешивается. Для I10 сокращён срок отдельной тестовой сессии, затем дождались его фактического истечения.
- Python 3.12.13, uv 0.11.19, Node 24.22.1, pnpm 10.34.1, npm 11.19.1, Compose 5.3.1 и 2.24.0.
- Выпуск `payments-portal-sdk==0.1.0`, SHA-256 wheel `267614b1b380f809bdfc0c916226ea56a3b220225e7c44087b1bfb40acca5630`.

## Сводка запусков

| Проверка | HTTP | SDK |
|---|---:|---:|
| Backend с PostgreSQL | 1224 | 1375 |
| Frontend Vitest | 512 | 513 |
| Ошибки, пропуски в этих наборах | 0 | 0 |
| OpenAPI и TypeScript контракт | Пройдено | Пройдено |
| Сценарии I01–I12, подтверждённые в живом запуске | 12 из 12 | 12 из 12 |

Команды: `uv sync --locked --all-packages --all-groups --python 3.12`, `python scripts/test_backend.py --require-integration -q`, `pnpm exec vitest run --maxWorkers=2`, `bash ci/scripts/check-contracts.sh`. Установка пакета отдельно повторена без кеша, с `uv pip check` и импортом через `python -I`. Backend-тесты и Compose smoke используют контролируемые ответы Portal; результаты настоящего Portal указаны по строкам.

Проверка 2.24.0 выполнена на обеих версиях. Полный Compose smoke прошёл с обеими ролями worker и закрытым тестовым объектным хранилищем. Отдельная живая пара проверяет реальный протокол авторизации и не использует платные операции.

При повторной сверке 28 декабря сценарии I01–I12 и браузерные строки v1/A08, A10 и A12 прошли на двух отдельных стендах с Portal `4801feb6`. Для HTTP использован архив `02cace6`, для SDK — рабочее дерево `5b930a5`, где с `2424c1a` изменился только этот отчёт. Scope API и web запускались из исходников. Portal API использовал образ `sha256:be543fff0b2dea7ba1ece6747412350962d82fcb24953f85c43da8ce4527ad61` для HTTP и `sha256:66c0f5f720f2e2bbf5532217a021195b569dac6b0b8c180605b710aa3d8d420e` для SDK. В обоих случаях смонтирован чистый архив Portal `4801feb6`, у образов нет метки ревизии. Повтор F06 описан [отдельно](#подтверждение-f06).

На SDK повторно прошли 27 целевых проверок настроек клиента, TLS, `Retry-After` и чтения ответов. Проверка параллельных отказов использовала отдельную тестовую PostgreSQL.

Для коммита PR `2424c1a8b8574cbcda738dc22e7e29554bd78f5a` прошли backend, compose-minimum, containers, rebase и frontend. Задание `containers` собрало образы из merge-коммита `efdcebfe48af08f1b959654b804aa3a7bed5e8a5` и записало этот SHA в `org.opencontainers.image.revision`. [Application Checks](https://github.com/gushinets/ScopeCreepGuard/actions/runs/52281759468), [журнал сборки](https://github.com/gushinets/ScopeCreepGuard/actions/runs/52281759468/job/161683505592).

### Образы первой проверки

| Ревизия и роль | ID или digest | Метка ревизии |
|---|---|---|
| HTTP API | `sha256:9c8a1eb512a20c2c3108ab3df57cf58108900c113e82bf48db24eb3565f81599` | `02cace6` |
| HTTP worker | `sha256:3f71b2cfb2bf012ee99d7b17ec8e1b2a5a5f33210f1105d4f60ab213d380772b` | `02cace6` |
| HTTP frontend | `sha256:057076d2adac6fbb175d5a5281369d0fd3e5c5e2cace7df8166f37dd65cd9f2d` | `02cace6` |
| SDK API, локальный A03 | `sha256:fddce5569f8f622d5f749fa7a57192ce0128a845a00c9efe6448aef15372932d` | `2424c1a` |
| SDK API, CI | `sha256:3401999b52b403036542215258c4c49c6862f884e8ad49d28e5cd8439b63471f` | `efdcebfe48af08f1b959654b804aa3a7bed5e8a5` |
| SDK worker, CI | `sha256:06251972ee344deaafb60cf639e38b810af9f1b95f3288e850e9fd2ff0271bc8` | `efdcebfe48af08f1b959654b804aa3a7bed5e8a5` |
| SDK frontend, CI | `sha256:9654898f89e92037604a6010408cd33ba31ca51cfe373af16a1bad638566df2f` | `efdcebfe48af08f1b959654b804aa3a7bed5e8a5` |
| Portal API, live SDK | `sha256:1ba6c4c3fc4f3ccb4b96636b1f9da60f6ea926978f1ebb4b7f43f0f72f0cf4d4` | Метки нет; смонтирована чистая копия `4801feb6` |
| Portal API, live HTTP | `sha256:a82aa7dce65d058565dd27367b65b57c13ef309e3c73585f8bdc9a90b9272213` | Метки нет; смонтирована чистая копия `4801feb6` |
| PostgreSQL fixture для pytest | `sha256:84962f84a57fd2e6333de040999ad81cb6497e10bbf428579955fec06c5db325` | Метки проекта нет |

### DEV-1078

| ID | Результат | Проверка |
|---|---|---|
| A01 | Пройдено | Сверены backend и uv.lock, SHA-256 скачанного wheel совпал, HTTPX 0.28.1. |
| A02 | Пройдено | uv 0.11.19 sync --no-cache --locked в git archive, uv pip check и изолированный импорт. |
| A03 | Пройдено | API-образ из чистой копии `2424c1a` получил её метку `SOURCE_REVISION`. Изолированный импорт через `python -I` в runtime подтвердил SDK 0.1.0. |
| A04 | Пройдено | [CI для `01f8627d59afbb1bc3240d241af7e5df315bf552`](https://github.com/gushinets/ScopeCreepGuard/actions/runs/52303701463) проверил merge-коммит `4644230161c267be56a62671d21e78cdea4be923`. Оба задания установили закреплённый wheel `payments-portal-sdk==0.1.0`. [Backend](https://github.com/gushinets/ScopeCreepGuard/actions/runs/52303701463/job/161756628859) прошёл 1 375 тестов, включая расширенные проверки D07, [containers](https://github.com/gushinets/ScopeCreepGuard/actions/runs/52303701463/job/161756628926) прошёл полный Compose smoke. |
| B01 | Пройдено | test_begin_delegates_to_the_sdk_without_http. |
| B02 | Пройдено | test_exchange_proves_the_delegation_and_returns_only_a_verified_owner; наблюдение SDK, X и T, поля и срок. |
| B03 | Пройдено | test_introspection_delegates_the_saved_credential_to_the_sdk. |
| B04 | Пройдено | test_only_the_anytoolai_adapter_imports_the_public_sdk, сравнение PortalPort, wire.py и current_owner. |
| B05 | Пройдено | `test_portal_bootstrap_passes_configured_sdk_arguments` проверяет передачу настроек с бюджетами `4/1`, `30/1` и `4/30` для локального HTTP и production HTTPS. `test_portal_timeouts_are_bounded` отклоняет `31` для каждого бюджета. |
| B06 | Пройдено | test_application_shutdown_awaits_the_sdk_transport. |
| C01 | Пройдено | Четыре сопоставления ошибок, отсутствие SDK context/cause, отказ short до SDK и HTTP-статусы. |
| C02 | Пройдено | `test_exchange_only_forwards_retry_after_from_the_failed_call` проверяет один X и один T. После X с `Retry-After: 19` отказы T без заголовка, с `7` и до получения ответа дают соответственно пустое значение, `7` и пустое значение. |
| C03 | Пройдено | `test_concurrent_introspection_failures_keep_their_own_retry_after` с PostgreSQL возвращает обоим параллельным запросам и следующему запросу `503 errors.portalUnavailable`. Заголовок `Retry-After: 17` получает только запрос, которому Portal вернул `429`. После восстановления обе сессии снова получают `200`. |
| C04 | Пройдено | `test_retry_after_accepts_only_one_bounded_delta` принимает `1` и `999999`, отклоняет `0`, `01`, `1000000`, `-1`, HTTP-дату и дублированный заголовок. |
| C05 | Пройдено | Проверки в `test_portal_identity` и `test_portal_client` подтверждают TLS, отключение proxy окружения, повторов и перенаправлений. Для `200`, `401` и `503` прочитано 3, 3 и 0 фрагментов, потоки закрыты. Порог после распаковки составляет 16 384 байта. |
| C06 | Пройдено | test_callback_fails_closed_on_every_portal_refusal и test_lost_answers_fail_closed_without_a_retry. |
| D01 | Пройдено | B10, B11, B14 из матрицы v1. Оба backend-прогона прошли. |
| D02 | Пройдено | v1/D10 и E04. PostgreSQL, порядок фиксации ревизии и закрытие по сроку. |
| D03 | Пройдено | v1/G10–G12. test_portal_journey с двумя владельцами, API, БД и worker. |
| D04 | Пройдено | v1/B17, E12, E13, F03. Прошли server и frontend проверки на обеих версиях. |
| D05 | Пройдено | Эталон RFC 7636 и независимый тестовый S256; сохранённое поведение PortalDouble. |
| D06 | Пройдено | Ruff, проверка формата, mypy на Linux и win32 успешно в CI; SDK импортируется публично. |
| D07 | Пройдено | [Проверка с PostgreSQL и положительными контролями](#подтверждение-d07) для v1/B05, B06 и B09. |
| E01 | Отчёт собран | Порядок всех 120 ID сверен. По каждой исходной строке записаны результаты HTTP и SDK. |
| E02 | Отчёт собран | В отчёте исходный и итоговый SHA, Portal SHA, версии инструментов, wheel, порты и метки образов. |
| E03 | Открыто | Чистая установка SHA-закреплённого wheel выполнена, инструкция подготовлена. Передача и подтверждение ожидаются. |
| E04 | Отчёт собран | Хронология, удалённое дублирование, обязанности Scope и ограничения SDK сведены в раздел для DEV-1066. |
| E05 | Пройдено | Сверено правило паузы из DEV-1077 и сохранение HTTP-базы PR #71. Автоматического fallback на повтор X нет. |
| I01 | Пройдено на обеих версиях | На отдельном callback счётчики Portal выросли на один `200` для X и один `200` для T. Scope сохранил тот же UUID, ревизию `1` и ранний срок делегации. При чтении пустого полного каталога на адресах продуктов не было соединений от Portal. |
| I02 | Пройдено на обеих версиях | Readiness Portal и Scope вернула `200`. Ответ на старт с `localhost` содержал только `authorizeUrl` для `scope-creep-guard`. Проверены адрес API, контур `anytoolai/ru` и направления ключей. Web-процессы запущены без служебных ключей. |
| I03 | Пройдено на обеих версиях | Callback в настройках трёх участников совпал. Portal вернул `200` с кодом и сроком. Браузер вернулся на `http://localhost:3000/portal-session/callback` и очистил фрагмент до POST. Scope получил только `code` и `state` и вернул `200` с `user.id` и `returnTo`. |
| I04 | Пройдено на обеих версиях | `GET /api/catalog/products` до и после регистрации вернул `200`, `Cache-Control: no-store`, пустой список и `completeness=complete`. |
| I05 | Пройдено на обеих версиях | [Обмен кода вторым потребителем и последующая интроспекция](#подтверждение-i05-и-i11). |
| I06 | Пройдено на обеих версиях | После регистрации и подтверждения через Mailpit callback вернул `200` с новым локальным `user.id`. В БД один профиль для подтверждённого владельца, email и хеш пароля пусты. `/api/auth/me` вернул `200` только с локальным `user.id`. |
| I07 | Пройдено на обеих версиях | В отдельном браузере вход подтверждённого пользователя вернул `200` с прежним локальным `user.id` и разрешённым `returnTo`. Число пользователей и профилей осталось прежним. |
| I08 | Пройдено на обеих версиях | `/api/auth/me` вернул `200` с локальным `user.id`, оба чтения `/api/v2/projects` — `200` с пустым списком. На каждый запрос пришлись один T с `200` и ноль X. Ответы Scope не содержали токен Portal. |
| I09 | Пройдено на обеих версиях | При активной попытке `POST /api/auth/logout` вернул `200` и `ok=true`, очистил cookie с `Max-Age=0` и не вызвал X или T. Старая cookie получила `401 errors.authRequired`, отменённый callback — `401 errors.portalLoginInvalid`. |
| I10 | Пройдено на обеих версиях | [Старую cookie проверили после раннего срока делегации](#подтверждение-i10). Scope вернул `401 errors.authRequired` и удалил строку сессии без интроспекции. Истечение во время уже запущенной интроспекции покрывает D02. |
| I11 | Пройдено на обеих версиях | [Проверка старой cookie A до повторного входа](#подтверждение-i05-и-i11). |
| I12 | Пройдено на обеих версиях | После остановки только Portal API `/api/auth/me` вернул `503 errors.portalUnavailable`. Запись этой сессии сохранилась. После запуска того же API прежняя cookie получила `200` с тем же `user.id`, один T с `200` и ноль X. |

#### Подтверждение I05 и I11

В I05 для `scg-control` зарегистрировали отдельный ключ и разрешение `backend-session:exchange`. Контрольный запрос использовал код из текущего callback и verifier, сохранённый сервером для той же попытки. Scope продолжил тот же callback после контрольного отказа. Оба клиента проверяют `consumer_id` в ответе интроспекции. Дополнительный запрос проверял идентификатор потребителя у делегации, которую Scope сохранил после успешного callback.

В I11 Portal завершил родительскую сессию A с `200` и `status=logged_out`. Проверки старой cookie и старой делегации выполнили до нового входа A. Служебные ключи, значения cookie, коды и verifier в результаты не включены.

| Ревизия Scope | I05 · контрольный `exchange` | I05 · вход Scope и интроспекция | I11 · прежний сеанс A | I11 · B и повторный вход A |
|---|---|---|---|---|
| HTTP `02cace6b97f4c9a1fd573c1ac06d58b8bd3f5b19` | Тот же код и PKCE verifier до истечения срока кода. Portal вернул `401 backend_session_code_invalid` без токена. | Callback вернул `200` с `user.id`. По одному `200` для X и T. Дополнительная интроспекция сохранённой делегации вернула `200` с `consumer_id=scope-creep-guard`. | `/api/auth/me` с исходной cookie вернул `401 errors.authRequired`. Portal вернул `401 backend_parent_authority_invalid` для прежней делегации. | B получил `200`. Повторный вход A вернул исходного владельца. Число пользователей и профилей не изменилось. |
| SDK `2424c1a8b8574cbcda738dc22e7e29554bd78f5a` | Тот же код и PKCE verifier до истечения срока кода. Portal вернул `401 backend_session_code_invalid` без токена. | Callback вернул `200` с `user.id`. По одному `200` для X и T. Дополнительная интроспекция сохранённой делегации вернула `200` с `consumer_id=scope-creep-guard`. | `/api/auth/me` с исходной cookie вернул `401 errors.authRequired`. Portal вернул `401 backend_parent_authority_invalid` для прежней делегации. | B получил `200`. Повторный вход A вернул исходного владельца. Число пользователей и профилей не изменилось. |

#### Подтверждение I10

Перед выдачей кода срок родительской сессии тестового пользователя в Portal ограничили 22 секундами от текущего времени. Scope при успешном входе записал локальный срок на 5 секунд раньше срока родителя с учётом настройки clock skew. После фактического истечения предъявили исходную cookie. По счётчикам Portal учли все запросы T независимо от статуса ответа.

| Scope | Строки сессии по прежней cookie перед запросом | Ответ Scope | Строки после запроса | Новые запросы T |
|---|---:|---|---:|---:|
| HTTP `02cace6b97f4c9a1fd573c1ac06d58b8bd3f5b19` | 1 | `401 errors.authRequired` | 0 | 0 |
| SDK `81d365ea2f6a3b361b6eae2aaf743584041dcbf3` | 1 | `401 errors.authRequired` | 0 | 0 |

В повторе I10 Scope запускали из исходников. На SDK между `2424c1a` и `81d365e` менялся только отчёт. На обеих сторонах использовали чистый архив Portal `4801feb6`. ID образа Portal API для HTTP — `sha256:03431104bd32b74c6f94697ad099115d7a4ce21020e4db6cb406dc494ea9b461`, для SDK — `sha256:77739fdf267d529c1c51bef9ef2ff5ec27c6730e9e4bf69108d3bb354e8bd793`. Меток ревизии на этих образах нет.

#### Подтверждение D07

В [PostgreSQL-тестах входа](../../../backend/tests/integration/test_portal_sessions.py) приложение проходит `lifespan` с настоящей тестовой БД. Наблюдатели вызывают исходные `begin` и `exchange` SDK и считают обращения к ним. HTTP-ответы Portal задаёт двойник. Для сравнения те же запросы и проверки прогнали на архиве `02cace6` с наблюдателями методов прежнего HTTP-клиента. Оба теста прошли на HTTP и на SDK.

| Сценарий | Фактический результат на обеих версиях |
|---|---|
| v1/B05 | Подмена callback и остальные недопустимые тела `/api/auth/start` дали `400 errors.requestBodyInvalid` с `Cache-Control: no-store`. Вызовов `begin` и `exchange` было 0, строк попыток и сессий — 0. Валидный старт вызвал `begin`. |
| v1/B06 | Запрещённый Origin на `/start`, `/callback` и `/logout` дал `403 errors.requestFailed` даже с неразбираемым JSON. Ответы содержали `no-store`. Счётчики вызовов, попыток и сессий не изменились. |
| v1/B09 | Неполные тела, неверный тип и лишнее поле при действующей попытке дали `400 errors.requestBodyInvalid` с `no-store`. В БД осталась одна незавершённая попытка без сессии, `exchange` не вызывался. Корректная пара из той же попытки дала `200` и ровно один вызов `exchange`. |

### DEV-1057 v1

Строки сохранены в исходном порядке. Обозначение pytest или Vitest указывает на прохождение ранее сопоставленных автопроверок в новом прогоне, а не на отдельный ручной повтор каждого варианта. Для live-строк указан факт повторного наблюдения на каждом SHA.

| ID | HTTP | SDK | Проверка |
|---|---|---|---|
| A01 | Пройдено · Vitest | Пройдено · Vitest | portal-routes: protected route redirects with returnTo |
| A02 | Пройдено · Vitest | Пройдено · Vitest | portal-routes: register has one Portal action, login rendered the same shell in S |
| A03 | Пройдено · браузер + Portal | Пройдено · браузер + Portal | I06 · browser registration, inbox, confirmation and new local profile |
| A04 | Пройдено · браузер + Portal | Пройдено · браузер + Portal | I07 · separate browser and same local id |
| A05 | Пройдено · Vitest | Пройдено · Vitest | portal-callback: signed-in redirect, portal-routes: callback stays reachable |
| A06 | Пройдено · Vitest | Пройдено · Vitest | portal-sign-in: no second start while waiting |
| A07 | Пройдено · Vitest | Пройдено · Vitest | portal-sign-in: dependency and transport refusals, focus |
| A08 | Пройдено · браузер + Portal | Пройдено · браузер + Portal | Смена origin 127.0.0.1 → localhost, создание попытки и завершение на localhost. |
| A09 | Пройдено · Vitest | Пройдено · Vitest | portal-sign-in: ambiguous result; portal.test: bad destinations |
| A10 | Пройдено · браузер + Portal | Пройдено · браузер + Portal | Отдельные входы с /history и /drafts?draftPage=2. |
| A11 | Пройдено · pytest | Пройдено · pytest | portal_sessions: test_start_keeps_only_a_local_return_to_and_refuses_client_parameters |
| A12 | Пройдено · браузер + Portal | Пройдено · браузер + Portal | Исходный /drafts?draftPage=2#list и возврат без фрагмента. |
| B01 | Пройдено · pytest | Пройдено · pytest | portal_identity: independent attempts and RFC 7636; portal_sessions: stored verifier checked |
| B02 | Пройдено · pytest | Пройдено · pytest | portal_identity: test_authorization_carries_exactly_the_four_parameters_without_a_callback |
| B03 | Пройдено · Vitest | Пройдено · Vitest | portal.test: rejects missing, added, repeated, plain, short and empty parameters |
| B04 | Пройдено · pytest | Пройдено · pytest | portal_sessions: test_start_binds_one_browser_attempt_and_returns_the_authorize_page |
| B05 | Пройдено · pytest | Пройдено · pytest | [D07](#подтверждение-d07) проверяет неверные тела старта на PostgreSQL и подтверждает чувствительность счётчика валидным стартом. |
| B06 | Пройдено · pytest | Пройдено · pytest | [D07](#подтверждение-d07) проверяет запрещённый Origin до разбора тела с PostgreSQL, включая `/callback` и `/logout` при незавершённой попытке. |
| B07 | Пройдено · браузер + Portal | Пройдено · браузер + Portal | I03 · fixed callback and cleared fragment before POST |
| B08 | Пройдено · Vitest | Пройдено · Vitest | portal.test / portal-callback: unusable fragments erased and no exchange |
| B09 | Пройдено · pytest | Пройдено · pytest | [D07](#подтверждение-d07) проверяет неверные тела на действующей попытке и подтверждает её пригодность успешным callback. |
| B10 | Пройдено · pytest | Пройдено · pytest | portal_sessions: test_callback_refuses_wrong_state_replay_foreign_browser_and_races, state/browser/invalid length |
| B11 | Пройдено · pytest | Пройдено · pytest | portal_sessions: same test, replay and two concurrent callbacks |
| B12 | Пройдено · pytest | Пройдено · pytest | portal_sessions: same test, two attempts for one browser |
| B13 | Пройдено · pytest | Пройдено · pytest | portal_sessions: same test, separate 10-minute and 60-second expirations |
| B14 | Пройдено · pytest | Пройдено · pytest | portal_sessions: test_attempt_is_spent_and_committed_before_the_portal_call |
| B15 | Пройдено · Vitest | Пройдено · Vitest | portal.test: one exchange across remount; portal-callback: missing fragment and late answer after navigation |
| B16 | Пройдено · Vitest | Пройдено · Vitest | portal-callback: fresh sign-in following failed callback with current owner |
| B17 | Пройдено · pytest | Пройдено · pytest | portal_sessions: test_callback_rechecks_authority_after_exchange, three parameters |
| C01 | Пройдено · pytest | Пройдено · pytest | boundaries: server-side AnyToolAI integration; portal_sessions: protected reads; AST and unchanged service/routes diff |
| C02 | Пройдено · pytest | Пройдено · pytest | portal_identity: test_exchange_proves_the_delegation_and_returns_only_a_verified_owner |
| C03 | Пройдено · pytest | Пройдено · pytest | portal_identity: redirect and Set-Cookie tests |
| C04 | Пройдено · pytest | Пройдено · pytest | portal_identity: opaque bearer and strict V2 parameter sets |
| C05 | Пройдено · pytest | Пройдено · pytest | portal_identity: strict V2 per response and portal_sessions: dependency failures before session |
| C06 | Пройдено · pytest | Пройдено · pytest | portal_identity: non-JSON, malformed values, media and bounded decoded body |
| C07 | Пройдено · pytest | Пройдено · pytest | portal_identity: bad scope and UUID in both envelopes, inconsistent answers |
| C08 | Пройдено · pytest | Пройдено · pytest | portal_identity: strict dates and revision parameters, tests for earlier of both deadlines |
| C09 | Пройдено · pytest | Пройдено · pytest | portal_identity: inconsistent answers, equal and increasing revisions |
| C10 | Пройдено · pytest | Пройдено · pytest | portal_sessions: test_callback_fails_closed_on_every_portal_refusal, three valid refusals |
| C11 | Пройдено · pytest | Пройдено · pytest | portal_sessions and portal_identity: service failures and Retry-After cases |
| C12 | Пройдено · pytest | Пройдено · pytest | portal_sessions: lost answer after consumption, repeated callback, no owner |
| C13 | Пройдено · pytest | Пройдено · pytest | portal_identity: no refusal or success carries a secret; auth response cache controls |
| D01 | Пройдено · pytest | Пройдено · pytest | portal_sessions: test_callback_opens_a_server_session_after_exchange_and_introspection |
| D02 | Пройдено · pytest | Пройдено · pytest | portal_sessions: successful repeat replaces browser session, preserves owner |
| D03 | Пройдено · pytest | Пройдено · pytest | portal_storage: test_concurrent_first_logins_create_one_owner_with_one_profile |
| D04 | Пройдено · pytest | Пройдено · pytest | portal_storage: independent regions and triple uniqueness |
| D05 | Пройдено · pytest | Пройдено · pytest | portal_storage: test_owner_rows_hold_either_a_portal_identity_or_local_history |
| D06 | Пройдено · pytest | Пройдено · pytest | portal_storage: test_sessions_bind_only_to_a_portal_owner |
| D07 | Пройдено · pytest | Пройдено · pytest | portal_storage: test_profile_failure_rolls_back_the_owner_and_session |
| D08 | Пройдено · pytest | Пройдено · pytest | portal_sessions: test_failed_activity_write_preserves_previous_session |
| D09 | Пройдено · pytest | Пройдено · pytest | portal_sessions: test_expiry_during_profile_write_preserves_only_existing_policy |
| D10 | Пройдено · pytest | Пройдено · pytest | portal_storage: test_policy_revision_never_decreases_and_rolls_back_without_writing; portal_sessions: valid session survives rollback |
| D11 | Пройдено · pytest | Пройдено · pytest | profile_activity_runtime: test_authenticated_profile_api_and_browser_sessions, update/replay/internal field |
| D12 | Пройдено · pytest | Пройдено · pytest | profile_activity_runtime: same test, visitor cookie and separate browser |
| D13 | Пройдено · pytest | Пройдено · pytest | profile_activity_runtime: same test, read/replay vs explicit interaction |
| D14 | Пройдено · pytest | Пройдено · pytest | onboarding: test_persistence_isolation_and_terminal_concurrency |
| D15 | Пройдено · pytest | Пройдено · pytest | portal_storage: test_purge_removes_only_records_past_retention |
| E01 | Пройдено · pytest | Пройдено · pytest | portal_sessions: opaque and production secure cookies, deadline in first callback |
| E02 | Пройдено · pytest | Пройдено · pytest | portal_sessions: protected reads without cookie, malformed and stale JWT; late refusal race |
| E03 | Пройдено · pytest | Пройдено · pytest | portal_sessions: test_every_protected_request_introspects_and_isolates_owners; I08 live separately |
| E04 | Пройдено · pytest | Пройдено · pytest | `test_owner_verification_refusals_deadlines_and_dependency_failures` проверяет истечение во время интроспекции с двойником. [I10 на настоящем Portal](#подтверждение-i10) подтверждает удаление истёкшей строки без T. |
| E05 | Пройдено · pytest | Пройдено · pytest | portal_sessions: test_every_protected_request_introspects_and_isolates_owners, changed UUID |
| E06 | Пройдено · pytest | Пройдено · pytest | `portal_journey` проверяет отзыв на двойнике, сохранение доступа B и восстановление данных A. [I11 на настоящем Portal](#подтверждение-i05-и-i11) отдельно подтверждает отказ для прежней cookie A до нового входа. |
| E07 | Пройдено · pytest | Пройдено · pytest | `portal_sessions` проверяет временный отказ, `429` и некорректный ответ двойника. В I12 настоящий Portal проверен отдельно с той же cookie до сбоя и после восстановления. |
| E08 | Пройдено · pytest | Пройдено · pytest | portal_journey: missing Portal, project/analysis admission and no operations |
| E09 | Пройдено · Vitest | Пройдено · Vitest | portal-routes: initial /me 503, no guest actions, retry busy and 401 goes to sign-in |
| E10 | Пройдено · Vitest | Пройдено · Vitest | workspace-outage: background 503 preserves unsaved project form |
| E11 | Пройдено · Vitest | Пройдено · Vitest | session.test and portal-routes: focus and persisted pageshow recheck identity |
| E12 | Пройдено · pytest | Пройдено · pytest | portal_sessions: owner switch, stale X-SCG-Owner rejected before write |
| E13 | Пройдено · Vitest | Пройдено · Vitest | session.test: previous-owner refusals, stale identity and late success ignored, current 401 ends session |
| E14 | Пройдено · Vitest | Пройдено · Vitest | workflow-client and frontend client: abort owner-scoped polling and downloads |
| E15 | Пройдено · Vitest | Пройдено · Vitest | onboarding.test: delayed form_opened, queued skip, owner switch A → B |
| F01 | Пройдено · pytest | Пройдено · pytest | portal_sessions: logout with pending attempt; I09 live separately |
| F02 | Пройдено · pytest | Пройдено · pytest | portal_journey: one device logs out, second A session and B stay authorized |
| F03 | Пройдено · pytest | Пройдено · pytest | portal_sessions: test_logout_ends_the_session_and_late_answers_cannot_restore_access |
| F04 | Пройдено · Vitest | Пройдено · Vitest | portal-routes: signs out a recovered context during Portal outage |
| F05 | Пройдено · Vitest | Пройдено · Vitest | session.test / portal-routes: no mismatch recheck during logout, late focus result ignored |
| F06 | Пройдено · браузер + Portal | Пройдено · браузер + Portal | [Фактические наблюдения при остановке Portal](#подтверждение-f06) для обеих ревизий. |
| F07 | Пройдено · Vitest | Пройдено · Vitest | workspace-outage: cancel discard preserves form, explicit discard exits |
| F08 | Пройдено · pytest | Пройдено · pytest | portal_sessions: logout_covers_the_original_attempt_across_failures; workspace-outage: browser retries sign-out |
| F09 | Пройдено · pytest | Пройдено · pytest | portal_sessions: test_logout_retry_after_browser_restart_revokes_the_original_session |
| F10 | Пройдено · pytest | Пройдено · pytest | auth: test_logout_without_configuration_expires_the_cookie |
| G01 | Пройдено · pytest | Пройдено · pytest | portal_journey: two scopes from distinct browsers, profiles and empty B lists |
| G02 | Пройдено · pytest | Пройдено · pytest | persistent_workflow: saved edits and stale analysis tracking |
| G03 | Пройдено · pytest | Пройдено · pytest | persistent_workflow: test_atomic_saves_conflicts_and_completed_retries |
| G04 | Пройдено · pytest | Пройдено · pytest | draft_collection: test_collection_filters_pages_exports_and_ownership |
| G05 | Пройдено · pytest | Пройдено · pytest | draft_collection: same test, single and collection CSV plus owner check |
| G06 | Пройдено · pytest | Пройдено · pytest | portal_journey: analyzed result out_of_scope and three tones, regenerated reply |
| G07 | Пройдено · pytest | Пройдено · pytest | portal_journey: 8 hours, 240 USD, linked automatic and explicit history |
| G08 | Пройдено · pytest | Пройдено · pytest | test_current_preview_references: PDF read does not mutate DB, unfamiliar references return 404, malformed project returns 400 |
| G09 | Пройдено · pytest | Пройдено · pytest | portal_journey: finalized history document, asynchronous export and real PDF |
| G10 | Пройдено · pytest | Пройдено · pytest | portal_journey: B's direct ID reads of A, 404, retained A records |
| G11 | Пройдено · pytest | Пройдено · pytest | portal_journey: B's direct ID mutations of A, 404, unchanged revision/counts/provider calls |
| G12 | Пройдено · pytest | Пройдено · pytest | portal_journey: B's export list, creation, status and download, 404 and no new job |
| G13 | Пройдено · pytest | Пройдено · pytest | portal_journey: B owns its own draft and analysis, A remains unchanged |
| G14 | Пройдено · pytest | Пройдено · pytest | portal_journey: second device gets identical PDF, stable users/profiles, separate sessions |
| G15 | Пройдено · pytest | Пройдено · pytest | test_completed_check_archive_and_agreement_are_independent: archive, retained history, restoration and restored active list |
| G16 | Пройдено · pytest | Пройдено · pytest | portal_journey: workflow boundary branches, status 426/428/503 and healthy me |
| G17 | Пройдено · pytest | Пройдено · pytest | `test_history_evaluation_export_and_owner_isolation` в [test_remaining_workflows.py](../../../backend/tests/integration/test_remaining_workflows.py) задаёт владельца на старой схеме, проверяет отказ на чужую историю и выгрузку только своих оценок в JSONL. |
| H01 | Пройдено · Vitest | Пройдено · Vitest | persistent-navigation: unavailable draft falls back, server failure shown |
| H02 | Пройдено · Vitest | Пройдено · Vitest | persistent-navigation: URL, failed and superseded navigation |
| H03 | Пройдено · Vitest | Пройдено · Vitest | persistent-store and autosave-recovery.test: edits survive and are scoped by draft/owner |
| H04 | Пройдено · Vitest | Пройдено · Vitest | persistent-store: save before CSV, failed save blocks export, a later edit or changed page blocks stale download |
| H05 | Пройдено · Vitest | Пройдено · Vitest | session-locale and client-language-workflow: independent language, preserved commercial fields and explicit cancel |
| H06 | Пройдено · Vitest | Пройдено · Vitest | product-session and product-interaction: visibility, intervals and cancellation |
| I01 | Пройдено · pytest | Пройдено · pytest | auth: retired six routes and auth-only schema; check-contracts: regenerated types match |
| I02 | Пройдено · Vitest | Пройдено · Vitest | portal-routes: old recovery and confirmation paths redirect |
| I03 | Сверено по коду | Сверено по коду | Backend dependency and Compose review found no active local password hashing, SMTP, Mailpit or email worker. JWT references in frontend are draft-proof test fixtures, and DraftProofs signing remains present |
| I04 | Пройдено · pytest | Пройдено · pytest | auth: unconfigured 503; config: partial refused; Compose: worker configuration isolation |
| I05 | Пройдено · pytest | Пройдено · pytest | config: missing and empty AUTH_SECRET parameter cases |
| I06 | Пройдено · pytest | Пройдено · pytest | config: production and loopback URLs, exact permitted callback |
| I07 | Пройдено · pytest | Пройдено · pytest | config: consumer, scope, key and bounded timeouts |
| I08 | Пройдено · pytest | Пройдено · pytest | release_migration: test_populated_recovery_upgrade_drops_local_auth_and_keeps_history |
| I09 | Пройдено · pytest | Пройдено · pytest | release_migration and Compose smoke: repeated migration, drift and downgrade refusal |
| I10 | Пройдено · pytest | Пройдено · pytest | migration_lock and Compose smoke: contention, termination, timeout and retry |
| I11 | Пройдено · 5.3.1 и 2.24.0 | Пройдено · CI 2.24.0 и Compose | Корневой и deploy entry point, имена проекта и томов, настройки ролей. |
| I12 | Пройдено · Compose | Пройдено · Compose CI | container config: secret permitted only on backend, invalid config without key rejected |
| I13 | Пройдено · Compose | Пройдено · Compose CI | smoke: clean full stack through proxy with both workers, Portal double and disposable object store |
| I14 | Пройдено · Compose | Пройдено · Compose CI | smoke: existing volumes, absent external volume and failed migration/startup gates |
| I15 | Сверено по коду | Сверено по коду | README Portal settings and backup/recovery steps, .env.example, fixed callback in active config, en/ru login and error messages |

### Подтверждение F06

В каждом прогоне после редактирования черновика остановили только API настоящего Payment Portal и пропустили запрос сохранения в Scope. Portal оставался остановленным до завершения выхода.

| Ревизия Scope | Сохранение черновика | Отмена выхода | Подтверждение выхода |
|---|---|---|---|
| HTTP `02cace6b97f4c9a1fd573c1ac06d58b8bd3f5b19` | `PUT /api/v2/drafts/{id}` вернул `503`. | Браузер показал предупреждение о несохранённом черновике. После отмены текст остался, запросов `POST /api/auth/logout` было `0`. | После подтверждения `POST /api/auth/logout` вернул `200`. |
| SDK `2424c1a8b8574cbcda738dc22e7e29554bd78f5a` | `PUT /api/v2/drafts/{id}` вернул `503`. | Браузер показал предупреждение о несохранённом черновике. После отмены текст остался, запросов `POST /api/auth/logout` было `0`. | После подтверждения `POST /api/auth/logout` вернул `200`. |

При повторной сверке F06 на SDK прошёл. В общем повторе на HTTP сценарий завершился таймаутом ожидания. Отдельный повтор на `02cace6` прошёл по всем трём колонкам таблицы. В нём использован образ Portal API `sha256:c3ec8f3a62f5be3ee4cd349b3d9fb347d1e1d655968a374556087b5d8c8d6784` без метки ревизии со смонтированным архивом Portal `4801feb6`.

## Итог по критериям

- AC1–AC3: версия и хеш, конфигурация, установка, CI и поведение подтверждены; детали в матрице.
- AC4: сравнительные результаты зафиксированы по всем исходным ID; тесты использовали чистые ревизии и отдельные базы.
- AC5: чистая установка повторена, материалы подготовлены. Подтверждение передачи исполнителям остаётся открытым.

## Материалы для передачи

Для DEV-1057 и DEV-1079 использовать Python 3.12 и SDK `0.1.0`. Рабочий код Scope проверен на `2424c1a`. Расширенные проверки D07 вошли в `01f8627` и прошли в CI, указанном в A04. Установить [публичный wheel](https://github.com/gushinets/payments-portal/releases/tag/v0.1.0) по URL с `#sha256=267614b1b380f809bdfc0c916226ea56a3b220225e7c44087b1bfb40acca5630`, проверить импорт `from payments_portal_sdk import PortalClient`. Зарегистрировать отдельный consumer FitCheck, закрепить его callback в Portal, хранить сервисный ключ только на сервере. Сверить [README SDK](https://github.com/gushinets/payments-portal/blob/v0.1.0/sdk/python/README.md), [пример входа](https://github.com/gushinets/payments-portal/blob/v0.1.0/sdk/python/examples/sign_in.py) и [HTTP-контракт](https://github.com/gushinets/payments-portal/blob/v0.1.0/docs/contracts/product-backend-api/README.md).

Для DEV-1066: по исходному журналу подключение адаптера заняло около пяти минут агентского времени (08:07–08:12 UTC 25 декабря). Работа человека в том цикле не зафиксирована. Ожидание отдельных проверок составило 7:32, 7:52, 5:41 и около 27 секунд. Прогоны перекрывались. Повторная проверка PR состоялась 28 декабря; backend на HTTP занял 346.57 с, на SDK 356.68 с. Удалены дубли генерации PKCE, обмена, интроспекции и V2-парсинга. Scope сохраняет свой порт, браузерную попытку, транзакции, владельцев, локальные сессии и трактовку отказов. В инструкции SDK стоит описать отсутствие Retry-After в исключении, отсутствие py.typed, обработку ошибочного сохранённого bearer и закрытие переданного транспорта.

Решение о паузе пилота относится к ожиданию первой покупки или превышению 3–4 дней. Сохраняется рабочая HTTP-интеграция из PR №71; решение о возобновлении согласуется с Михаилом. Материалы для передачи подготовлены. Подтверждение получения исполнителями DEV-1057 и DEV-1079 остаётся открытым.
