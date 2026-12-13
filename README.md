# Vicinae Wayland-only для Gentoo

[English](README.en.md)

Overlay собирает [Vicinae](https://github.com/vicinaehq/vicinae) из исходников через Portage для `~amd64`. Патч исключает бэкенды X11/XCB, сохраняя Wayland, layer shell и `xkbcommon`.

## Версии

<!-- vicinae-versions:start -->
| Пакет | Текущая версия | Резервная версия |
| --- | --- | --- |
| gui-apps/vicinae | 0.29.2 | — |
<!-- vicinae-versions:end -->

## Установка

Добавьте `/etc/portage/repos.conf/vicinae-overlay.conf`:

```ini
[vicinae-overlay]
location = /var/db/repos/vicinae-overlay
masters = gentoo
sync-type = git
sync-uri = https://github.com/vovanbl411/vicinae-overlay.git
auto-sync = yes
```

Разрешите `~amd64` для пакета, синхронизируйте overlay и проверьте план перед установкой:

```sh
emaint sync -r vicinae-overlay
emerge --ask gui-apps/vicinae::vicinae-overlay
```

Для расширений TypeScript добавьте `gui-apps/vicinae typescript-extensions` в `package.use` перед установкой. Флаг по умолчанию выключен и несовместим с `abi_x86_x32`. С ним Portage загружает npm-архивы из `SRC_URI` по двум lock-файлам, а модули устанавливаются без доступа к сети. Без него подготовка npm не запускается.

## Права и запуск

Для подстановки сниппетов отдельно проверьте права `vicinae-input-server`. Overlay не назначает capabilities и не меняет владельца или режим доступа помощника. Без нужных прав имитация ввода может не работать. Не предоставляйте лишних прав.

## Обновление и откат

В `main` принимаются стабильные релизы upstream. После обновления предыдущая текущая версия становится резервной. Для отката замените `X.Y.Z` в `emerge --ask =gui-apps/vicinae-X.Y.Z::vicinae-overlay` резервной версией из таблицы. Прочерк означает, что откат через overlay пока недоступен.

CI не собирает пакет и не проверяет работу под Wayland. См. [подготовку релизов](docs/AUTOMATION.md) и [проверки, безопасность и восстановление](docs/CI_AND_SECURITY.md).
