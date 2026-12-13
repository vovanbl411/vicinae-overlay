# Wayland-only Vicinae for Gentoo

[Русский](README.md)

This overlay builds [Vicinae](https://github.com/vicinaehq/vicinae) from source through Portage for `~amd64`. A patch removes the X11/XCB backends while retaining Wayland, layer shell and `xkbcommon`.

## Versions

<!-- vicinae-versions:start -->
| Package | Current | Fallback |
| --- | --- | --- |
| gui-apps/vicinae | 0.29.2 | — |
<!-- vicinae-versions:end -->

## Installation

Create `/etc/portage/repos.conf/vicinae-overlay.conf`:

```ini
[vicinae-overlay]
location = /var/db/repos/vicinae-overlay
masters = gentoo
sync-type = git
sync-uri = https://github.com/vovanbl411/vicinae-overlay.git
auto-sync = yes
```

Accept `~amd64` for the package, sync the overlay and review the plan before installing:

```sh
emaint sync -r vicinae-overlay
emerge --ask gui-apps/vicinae::vicinae-overlay
```

For TypeScript extensions, add `gui-apps/vicinae typescript-extensions` to `package.use` before installing. The flag is off by default and incompatible with `abi_x86_x32`. When enabled, Portage fetches npm archives via `SRC_URI` based on two lockfiles and modules are installed offline. Otherwise npm preparation is skipped.

## Permissions and runtime

For snippet expansion, review `vicinae-input-server` permissions separately. The overlay grants no capabilities and does not change helper ownership or mode. Simulated input may not work without appropriate access. Grant only the permissions needed.

## Updates and rollback

`main` accepts stable upstream releases. After an update the previous current version becomes the fallback. To roll back, replace `X.Y.Z` in `emerge --ask =gui-apps/vicinae-X.Y.Z::vicinae-overlay` with the fallback from the table. A dash means no rollback is available through this overlay yet.

CI does not build the package or test Wayland runtime behavior. See [release automation](docs/AUTOMATION.en.md) and [checks, security and recovery](docs/CI_AND_SECURITY.en.md).
