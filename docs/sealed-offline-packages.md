# Sealed offline packages («snowden mode»)

Передача зашифрованного контента модулей на десктоп-клиент так, чтобы при просмотре
на диске не оставалось ни одного байта открытого текста: ни файлов, ни превью,
ни кэша. Только оперативка, стриминг с расшифровкой на лету.

Универсальная система: любой модуль может отдавать sealed-пакеты по этим правилам,
десктоп-клиент их принимает по этим же правилам. Конкретика Vault (чья парольная
фраза, какие ресурсы) — в конце, механику делят все.

Статус: реализовано на узле (`app/core/crypto/transfer.py`,
`app/modules/vault/sealed_package.py`) и в клиенте (Rust NSP2 + sealed transfer);
см. §8 «Порядок внедрения».

## 0. Модель угроз и обещания

Есть у злоумышленника:

- дамп БД узла, весь трафик, все файлы пакетов на диске клиента, украденный диск —
  видит только шифртекст. Содержимое — задача офлайн-перебора парольной фразы,
  как у запертого Vault сегодня.
- запущенный разблокированный клиент в руках владельца — всё видно, это нормально.

Обещаем:

1. Открытый текст существует только в RAM: ключи, расшифрованные чанки, кадры.
2. На диск не пишется ничего открытого: ни файлы, ни превью/постеры, ни миниатюры,
   ни data:-URL, ни логи с контентом, ни своп по нашей воле (ниже про residual).
3. WebView/рендер не кэширует: ни дисковый, ни memory-кэш после лока.
4. Старый клиент, не знающий sealed, пакет не открывает вообще (fail closed),
   а не «открывает с дырками».

Явно НЕ обещаем (residual, честно в UI не врём):

- RAM-форензика включённой машины, cold boot, hibernation-файл ОС.
- Своп/подкачка ОС: свой `mlock` делаем где можем (ключи), чужой pagefile
  контролировать не можем. Рекомендация: FDE + отключённый hibernate.
- Скриншоты средствами ОС, shoulder surfing.
- Скомпрометированная ОС.

Парольная фраза — весь секрет (без pepper), как у Vault: соль и параметры в открытую,
всё остальное — перебор.

## 1. Термины

- **Sealed-пакет** — офлайн-пакет, чьи data-ресурсы лежат в манифесте и на диске
  только шифртекстом. Признак — объект `sealing` на верхнем уровне манифеста.
- **Package DEK** — случайный 32-байтный ключ пакета (на версию пакета; новый снапшот
  с новым содержимым MAY ротировать DEK, wrapped_dek в манифесте соответственно новый).
- **KEK** — ключ из парольной фразы через Argon2id, живёт только в RAM, только пока
  пакет разблокирован.
- **Resource key** — подключ ресурса, выводится из DEK через HKDF, никогда не хранится.

## 2. Криптография (точная, общая для узла и клиента)

Выбор примитивов — пересечение возможностей сторон:

- Узел (Python `cryptography`): AES-GCM, ChaCha20-Poly1305 (12-байтный nonce, НЕ XChaCha —
  его в `cryptography` нет), HKDF-SHA256, Argon2id.
- Клиент (Rust): `argon2`, `chacha20poly1305` (IETF-вариант с nonce 12 — НЕ XChaCha
  из соседнего `credentials.rs`), `hkdf`, `sha2`, `unicode-normalization` (NFC),
  `zeroize`. Реализация: `netsanctum-desktop/src-tauri/src/nsp2/`.

Отсюда фиксируем для sealed-пакетов:

- Шифр: **ChaCha20-Poly1305 IETF, nonce 12 байт**. XChaCha НЕ использовать
  (узел его не умеет, а два разных шифра — два места для ошибки).
- KDF: **Argon2id v1.3, output 32 байта, salt 16 байт, m=65536 KiB, t=3, p=1**.
  `p=1` обязательно: валидаторы с обеих сторон — узел `p ∈ 1..=16`,
  клиент `p ∈ 1..=4`, пересечение диктует единицу (заодно дешевле на мобильных).
  Читатель проверяет параметры ДО аллокации в границах
  `m ∈ 32768..=262144, t ∈ 1..=10, p ∈ 1..=4` и отказывает иначе.
- Парольная фраза: сначала **NFC-нормализация** (совместимость с узлом), затем UTF-8.
- HKDF-SHA256 для подключей (ниже).

### 2.1 Иерархия ключей

```text
passphrase (вводит пользователь, в RAM, zeroize)
  → Argon2id(salt_16, m=65536, t=3, p=1) → KEK_32 (RAM, zeroize)
  → ChaCha20(KEK).open(wrapped_dek, aad=wrap_aad) → DEK_32 (RAM, zeroize)
  → HKDF-SHA256(DEK, salt="ns:sealed-pkg:res:v1"||package_id, info=canonical_url)
      → resource_key_32 (RAM, zeroize, per resource)
```

`wrap_aad = b"ns:sealed-pkg:wrap:v1" || u16be(len(package_id)) || package_id
|| u16be(len(canonical_kdf_json)) || canonical_kdf_json || salt_16`.

`canonical_kdf_json` — JSON с сортировкой ключей и компактными разделителями
(та же канонизация, что `canonical_params` на узле).

`canonical_url` — URL ресурса как в манифесте (включая query).

### 2.2 Малые ресурсы (JSON/HTML-данные — целиком в RAM)

Байты: `nonce(12) || ChaCha20(resource_key, nonce, plaintext, aad)`,
`aad = b"ns:sealed-pkg:res:v1" || u16be(len(url)) || url || u64be(plaintext_len)`.

### 2.3 Большие ресурсы (видео/аудио — чанками, seekable)

Чанк 1 MiB. Байты:

```text
header(33): magic "NSSEAL\x01\x00\x00"(9) || file_nonce(8, random per resource)
          || chunk_size u32be || plaintext_len u64be || chunk_count u32be
chunk[i]:   ChaCha20(resource_key, nonce=file_nonce||u32be(i), chunk_i,
                     aad=chunk_aad||u32be(i))
chunk_aad = magic || 0x00 || file_nonce || url_utf8
          || chunk_size u32be || plaintext_len u64be || chunk_count u32be
```

Заголовок сам по себе НЕ аутентифицирован, но `plaintext_len`, `chunk_size`,
`chunk_count` входят в AAD каждого чанка: подмена заголовка валит тег —
fail closed. Заголовок — недоверенный ввод, длина из него для Content-Length
допустима только потому, что любой чанк мимо неё не расшифруется.

### 2.4 Что открыто, что секретно

Открыто by design (в манифесте, на диске): соль, параметры KDF, `wrapped_dek`,
URL, mime plaintext, число ресурсов. `size`/`sha256` sealed-ресурсы не несут
(см. ниже). Секрет: парольная фраза, KEK, DEK, resource keys, весь plaintext.

`size`/`sha256` в манифесте — по шифртексту. Существующий путь проверки закачки
и CAS на клиенте работает без изменений: хеш сошёлся → байты те самые →
только потом расшифровка.

## 3. Расширение манифеста (совместимость — fail closed)

```json
{
  "schema_version": 1,
  "package_id": "vault_sealed_5",
  "sealing": {
    "version": 1,
    "kdf": {"algorithm": "argon2id", "memory_kib": 65536, "iterations": 3, "parallelism": 1},
    "salt": "base64url(16)",
    "wrapped_dek": "base64url(nonce(12) || ct(48))"
  },
  "resources": [
    {"url": "/api/vault/sealed/5/items?package_id=vault_sealed_5", "type": "sealed",
     "mime": "application/json"},
    {"url": "/api/vault/sealed/media/9?package_id=vault_sealed_5", "type": "sealed",
     "mime": "video/mp4"}
  ]
}
```

Sealed-ресурсы НЕ несут `size`/`sha256`: каждые байты генерируются со свежими
nonce, поэтому хеш манифеста никогда бы не сошёлся. Это документированный
legacy-фолбэк стандарта (байты всегда качаются заново и проверяются
расшифровкой, а не сравнением хеша) — тот же режим, что у динамического NSP.

Правила:

- Поле `sealing` на верхнем уровне = «пакет sealed». Клиент БЕЗ поддержки sealed
  ОБЯЗАН такой пакет не открывать («требуется обновление»), а не открывать
  частично. Клиенты с поддержкой: ресурсы `type: "sealed"` идут только через
  sealed-тракт (п.5).
- `type: "sealed"` — новый тип ресурса. Неизвестные типы старые клиенты и так
  пропускают, но верхнеуровневый `sealing` страхует от «открыть с дырками».
  Реализация на узле: `sealed` в `RESOURCE_TYPES`, hybrid держит sealed
  standalone, в NSP они не пакуются никогда.
- `mime` — mime **plaintext**, нужен шлюзу для Content-Type (из шифртекста не вывести).
- `plain_size` НЕ кладём: длина plaintext недоверенная до расшифровки, шлюз берёт её
  из заголовка чанкового конверта (аутентичность — через теги чанков, fail closed).

## 4. Правила продюсера (любой модуль)

- Снапшот полный, как у обычных пакетов; sealed и plaintext НЕ смешиваются в одном
  пакете: либо пакет sealed целиком (кодshell разрешается открытый только если он
  не несёт данных — на практике sealed-пакеты состоят только из sealed-ресурсов).
- Код (html/css/js) — открыткой можно; данные (json/binary/image/media) — только
  sealed. `data:`-URL внутри sealed JSON запрещены как plaintext: либо отдельный
  sealed-ресурс, либо опустить.
- Никаких превью/постеров/миниатюр в sealed-пакете — ни отдельных, ни
  «для удобства». Рендер отсутствующего постера = пустой кадр, это фича.
- Наружу только алиасы (типа `public_title`): настоящее имя sealed-сущности в
  манифест и URL не попадает.
- Резолвер пакета (`package_prefixes`/`package_resolver` уже generic в реестре)
  для sealed-префиксов валидирует строго: неизвестный id, незапечатанная
  коллекция — ValueError, не пустой список.

## 5. Поведение десктоп-клиента (NSP2)

Клиент работает только с контейнером NSP2 (`src-tauri/src/nsp2/`); модуля
`src/sealed/` и per-resource расшифровки на клиенте больше нет. Байтовые
правила — в `docs/nsp-v2-spec.md`.

### 5.1 Закачка sealed NSP2: пароль пользователя

Единый механизм для любого пакета с `nsp.sealed == true` — без Vault-специфичной
криптографии на клиенте:

1. Манифест загружается как обычно. Если он сам требует unlock (Vault sealed
   manifest), клиент на `423` получает токен через
   `POST /api/vault/collections/{id}/unlock` с `{"passphrase": "..."}` и
   повторяет запрос с `X-Vault-Unlock`. Если пароля ещё нет — нативный промпт
   и типизированная ошибка `PassphraseRequired`, чтобы UI спросил и повторил.
2. Контейнер запрашивается `POST nsp.url` с JSON `{"passphrase": "..."}`.
   Сервер проверяет пароль (для Vault — по обёртке коллекции) и **этим же
   паролем** шифрует NSP2 KeySlots.
3. Ответ — готовый стандартный NSP2. Клиент валидирует его `NspReader::open()`
   и атомарно кладёт в `packages/sealed/<container_id>.nsp` (`0600`). Файл
   открывается `NspReader::unlock(passphrase)` без сети.
4. Докачка `.part` — `GET nsp.url` с `Range` + `If-Range: <ETag>`; пароль в
   URL не попадает. Сервер отдаёт только тот закэшированный билд, чей SHA-256
   совпадает с `If-Range`; иначе `409`, и клиент начинает заново с `POST`.

Spool-кэш хранит только шифртекст; ключ кэша — дайджест
`SHA256("ns:vault:nsp2:spool:v1|" + collection_id + "|" + NFC(passphrase).utf8)`,
сам пароль на диск не пишется. В манифесте `nsp` остаются только стандартные
поля `url/size/sha256/sealed`.

**Нормализация пароля.** Ключ контейнера выводится из NFC-формы пароля (так же,
как unlock Vault). Слот сам говорит, по какому правилу записан: поле
`"pass_norm": "nfc"` — читатель делает ровно один запуск Argon2id, что бы ни
было набрано; поля нет — контейнер старый, и для не-NFC ввода пробуются NFC, затем
точные байты. Неизвестное значение — отказ до любого KDF. Подробности и
golden-векторы: `nsp-v2-spec.md`, «Passphrase normalization».

### 5.2 Открытие

1. Пользователь выбирает sealed-контейнер → нативный (НЕ WebView) промпт
   пароля. Пароль — в zeroize-буфер, ни в JS-состояние, ни в логи, ни на диск.
2. `NspReader::unlock`: границы KDF проверяются ДО Argon2id
   (`m 16384..=524288 KiB, t 1..=16, p 1..=8`), затем KEK → DEK (`slot_aad`),
   затем подключ индекса. Ошибка пароля и ошибка аутентификации не различаются.
3. Сессия шлюза создаётся с capability-кукой; DEK и подключи живут в
   zeroize-буферах до лока.

### 5.3 Шлюз: расшифровка только в RAM

`offline_gateway.rs` обслуживает контейнер по loopback:

- Стартовая страница — `package.root_url` индекса (вложенный макет, как пишет
  Python-продюсер), иначе top-level `root_url` (плоский макет Rust-writer'а),
  иначе `/`. Значение обязано начинаться с `/`, не с `//`, без `#`.
- URL ресурса — точная строка с query, как записана в индексе. Нормализации для
  ключа нет.
- Расшифровываются только покрытые чанки (по 64 KiB, nonce из индекса чанка,
  AAD 33 байта); Range отдаёт `206` с `Content-Range`, за пределами — `416`.
  Полный файл в RAM не собирается.
- Временные файлы с plaintext не создаются.
- Все ответы — `Cache-Control: no-store`; без валидной куки — `403`.

### 5.4 WebView и кэш

- Sealed-контент только через loopback-шлюз с per-unlock capability: кука
  ротируется при локе, старые URL умирают с `403`.
- Sealed-контейнер открывается на **обычном дашборде Vault** в package-режиме
  (`/vault/dashboard?package_id=vault_sealed_<id>`), как и несекретный пакет:
  те же шаблон и JS, поэтому карточки, воркспейс, превью и просмотр картинок
  и видео работают одинаково. Данные лежат в контейнере по тем же адресам, что
  строит `packageUrl()`: `/api/vault/stats`, `/api/vault/collections`,
  `/api/vault/package-items` (все с `?package_id=`) и
  `/api/vault/items/<id>/image|media|thumbnail?package_id=`. Внутри контейнера
  карточка открыта (`is_locked: false`, `is_sealed: false`), воркспейс — обычный
  (`is_encrypted: false`): сервера, у которого можно спросить пароль, нет.
  Карточка с blind-медиа не заявляет файла (`has_image`/`has_media` ложны).
- Service worker'ы для sealed-origin не используются.

### 5.5 Лок

Явный лок, idle-timeout 15 минут без запросов (`SEALED_IDLE_TIMEOUT`), скрытие
окна (`lock_sealed_best_effort`) и смерть процесса: zeroize DEK и подключей,
ротация capability, сессия забывается. Ключи никогда не persistятся.

### 5.6 Гигиена памяти (честно)

- Rust: `zeroize` для пароля, KEK, DEK, подключей и буферов чанков.
- JS: явного zeroize нет; JSON снимка парсится. Смягчение — лок и отсутствие
  персистентности.
- Своп/гибернация ОС — residual: требуем FDE на устройстве.

## 6. Совместимость

| Сторона | Пакет sealed | Поведение |
|---|---|---|
| Клиент ≥ 2.1.1 | Vault NSP2 | открывается: продюсер пишет `root_url` и на верхнем уровне индекса, и в `package` |
| Клиент до поддержки NSP2 | любой sealed | видит `sealing`/`nsp.sealed` и отказывает, частично не открывает |
| Любой клиент | NSP2, созданный до NFC-правила | открывается: читатель пробует точные байты вторым |
| Новый узел | `vault_all` | без изменений, sealed-ряды исключены как раньше |

`sealing` и `resources` в sealed-манифесте остаются как совместимость для
per-resource клиентов; NSP2-путь их не использует. Убирать их можно только
вместе с миграцией `sealed_pkg_*` и решением по старым клиентам.

## 7. Тесты (обе стороны)

- Golden-фикстуры NSP2 — побайтово одинаковые копии в
  `NetSanctum/tests/fixtures/nsp2/` и `netsanctum-desktop/tests/fixtures/nsp2/`:
  `unsealed_sample.nsp`, `sealed_sample.nsp`, `sealed_nfc.nsp`,
  `sealed_nfd_legacy.nsp`, `sealed_vault.nsp` и `nsp2_vectors.json`.
  Генератор: `tests/fixtures/write_nsp2_vectors.py`; ключи `--nfc-only` и
  `--vault-only` пересобирают часть, не трогая ASCII-golden'ы (в них вшит
  `static/tailwind.css`). Смена шаблона дашборда в фикстуре не видна (там заглушка); смена формата пакета требует `--vault-only` и копирования в
  обе стороны (`diff -rq`).
- Python: `python -m unittest tests.test_nsp2_format
  app.modules.vault.tests.test_vault_sealed_package ...` — формат, короткие
  чтения writer'а, нормализация пароля, Vault-фикстура, дашборд и URL данных/файлов.
- Rust: `cargo test --offline --lib` — читатель/писатель, кросс-проверка байтов
  Python-фикстур, шлюз (200/206/416/403, лок, оба макета `root_url`),
  `sealed_vault_container_opens_root_page_items_and_media`.
- Отказы: чужой пароль, битый тег, усечение, абсурдный KDF, неверная версия.
- Ручная проверка (не автоматизирована): sealed-коллекция → сохранить →
  открыть офлайн на десктопе и Android.

## 8. Порядок внедрения

1. ✅ Криптопримитивы узла, колонки `sealed_pkg_*`, эндпоинты
   `/api/vault/sealed/*`, резолвер `vault_sealed_*`.
2. ✅ Клиент: NSP2-читатель/писатель, закачка, шлюз с decrypt-on-serve и Range.
3. ✅ Vault NSP2: обычный дашборд внутри контейнера, реальные URL файлов, лимиты размера
   (снимок 32 MiB, legacy-медиа 512 MiB), NFC-пароль, устойчивый sealed-writer,
   шлюз читает оба макета `root_url`.
4. ✅ Golden-фикстура Vault и сквозные тесты в обоих репозиториях.
5. ✅ Метка `pass_norm` в KeySlot; тесты и понятные сообщения для лимитов
   32 MiB (данные карточек) и 512 MiB (старые нечанкованные файлы); проверка,
   что всё, что линкует страница дашборда, лежит в пакете
   (`PACKAGE_STATIC_ASSETS`); desktop показывает причину отказа узла (`422`).
6. Открыто: нативный OS-промпт пароля; решение по удалению per-resource `sealing`.

### Vault: sealed-продюсер

- Пакет на коллекцию: `package_id = vault_sealed_<collection_id>`. NSP2
  шифруется паролем, который пользователь вводит при скачивании: сервер
  сначала проверяет его по обёртке коллекции, затем использует как ключ
  контейнера.
- Состав контейнера: страница дашборда (`/vault/dashboard?package_id=...`,
  `text/html`), `/static/tailwind.css`, `/static/htmx.min.js`, JSON
  stats/collections/package-items и файлы карточек (картинка, видео, постер).
  Страница рендерится тем же шаблоном; в разметку попадает только этот воркспейс.
  Эндпоинты `/api/vault/sealed/<id>/items` и `/media/<id>` остались для клиентов,
  которые качают ресурсы по одному.
- Package DEK детерминирован: `HKDF(inbox_private, salt="ns:sealed-pkg:<id>",
  info="ns:sealed-pkg:dek:v1")`; `wrapped_dek` и соль лежат в
  `sealed_pkg_salt/sealed_pkg_wrapped` (создание, unlock, rekey). Манифест
  отдаёт stored копию, на лету не оборачивает.
- Эндпоинты (все требуют unlock-токен, `423` если заперт):
  `GET /api/vault/sealed/manifest?collection_id=` (`409`, если wrap ещё не создан),
  `GET /api/vault/sealed/<id>/items?package_id=`,
  `GET /api/vault/sealed/media/<item_id>?package_id=`,
  `POST /api/vault/sealed/<id>/nsp?package_id=` с `{"passphrase": "..."}`.
- `POST .../nsp` отдаёт `FLAG_SEALED | FLAG_PADDED` файл: `200` (или `206` при
  `Range`), `Cache-Control: private, no-store`, `X-Content-Type-Options:
  nosniff`; готовый контейнер лежит в spool-кэше (TTL 15 минут) только как
  шифртекст. `GET` с `Range` + `If-Range: <ETag>` — докачка.
- `package` в ответе содержит `root_url` и на верхнем уровне, и вложенно.
  Манифест: `nsp: {"url": ..., "size": null, "sha256": null, "sealed": true}`.

### Vault: несекретные пакеты по воркспейсам

- `vault_all` — весь несекретный Vault; `vault_space_<id>` — этот воркспейс и
  вложенные несекретные. Кнопка «Сохранить на устройство» берёт открытый
  воркспейс: sealed → `/api/vault/sealed/manifest?collection_id=`, обычный →
  `/api/vault/sync-manifest?collection_id=`, воркспейс не открыт → весь Vault.
- Страница, `stats`, `collections` и `package-items` для `vault_space_<id>`
  ограничены этим поддеревом: имена и счётчики чужих воркспейсов в разметку
  и данные не попадают. Sealed-воркспейс обрывает ветку: он и всё под ним в
  несекретный пакет не входят.
- Файлы карточек (`image`, `media`, `thumbnail`) пакуются, только если читаются
  прямо сейчас; карточка с отсутствующим или blind-файлом не заявляет его, иначе
  один 404 ломал бы сборку всего контейнера.
