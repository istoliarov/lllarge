# Перенос папок Smart Switch в альбомы iCloud Photos

В адаптере Windows реализованы создание личного альбома и добавление в него снимка или видео. Проверка прошла на синтетических ответах через настоящий HTTP-клиент с подменённым транспортом. Работа с действующей учётной записью Apple не проверялась.

## Источники

1 января 2027 года перед изучением кода проверено поле `stargazers_count` в GitHub API. Порог проекта — 1 000 звёзд.

| Репозиторий и счётчик GitHub | Что проверили в коде |
| --- | --- |
| [YashwanthKamireddi/Skykeep · 1 563](https://api.github.com/repos/YashwanthKamireddi/Skykeep) | [Создание CPLAlbum](https://github.com/YashwanthKamireddi/Skykeep/blob/068ee26a0228a0ce9f2678016e872db637725496/crates/quince-icloud/src/photos.rs#L1202-L1266), [добавление CPLContainerRelation](https://github.com/YashwanthKamireddi/Skykeep/blob/068ee26a0228a0ce9f2678016e872db637725496/crates/quince-icloud/src/photos.rs#L1355-L1449), [записи с заданным и назначенным сервером ID](https://github.com/YashwanthKamireddi/Skykeep/blob/068ee26a0228a0ce9f2678016e872db637725496/crates/quince-icloud/src/cloudkit.rs#L1606-L1658) |
| [rclone/rclone · 62 101](https://api.github.com/repos/rclone/rclone) | [Идентификатор связи объекта и альбома](https://github.com/rclone/rclone/blob/babfeb4683551bd1ff7bad22fa74ca8895a422bb/backend/iclouddrive/api/photos.go#L1230-L1240) |
| [icloud-photos-downloader/icloud_photos_downloader · 12 683](https://api.github.com/repos/icloud-photos-downloader/icloud_photos_downloader) | [Постраничное чтение и вложенные папки](https://github.com/icloud-photos-downloader/icloud_photos_downloader/blob/87ecd5f5dae4117ee3ba1a8c65e69f1de4e910c8/src/pyicloud_ipd/services/photos.py#L503-L568) |
| [picklepete/pyicloud · 2 878](https://api.github.com/repos/picklepete/pyicloud) | [Имена и запрос содержимого альбома по ID](https://github.com/picklepete/pyicloud/blob/622cd160d8a259db644c8b3f3c96f76795a12f74/pyicloud/services/photos.py#L161-L215) |

## Восстановление после обрыва

В CloudKit операция `create` допускает заданный клиентом `recordName` и отклоняет повторное создание записи с тем же именем. Результат можно прочитать по ID. [Создание записей](https://developer.apple.com/library/archive/documentation/DataManagement/Conceptual/CloudKitWebServicesReference/ModifyRecords.html) · [Поиск по ID](https://developer.apple.com/library/archive/documentation/DataManagement/Conceptual/CloudKitWebServicesReference/LookupRecords.html)

Skykeep получает ID нового альбома от сервера. В lllarge для восстановления после потери ответа ID заранее вычисляется из ключей аккаунта и операции. Это решение опирается на общие правила CloudKit. Публичная документация Apple не гарантирует приём такого ID частным сервисом Photos. При отказе приложение не создаёт альбом с другим ID и не выбирает одноимённый альбом.

Перед добавлением приложение проверяет тип и ID альбома и объекта, после записи повторно читает связь `<asset>-IN-<album>` и сверяет оба ID. Удалённые связи не восстанавливаются. Сбой действий с альбомом не требует повторной отправки файла.
