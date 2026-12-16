# Cómo contribuir a Deck Controller

<sub><a href="CONTRIBUTING.md">English</a> · <a href="CONTRIBUTING.es.md">Español</a></sub>

Gracias por ayudar. Deck Controller es un proyecto pequeño que se hace en tiempo libre, así que los reportes claros y los pull requests enfocados son los que más ayudan. Puedes abrir issues y pull requests en español o en inglés.

## Antes de empezar

- Busca primero en los [issues existentes](https://github.com/yeguacelestial/deck-controller/issues). Si el tuyo ya existe, déjale una reacción 👍 y cualquier dato nuevo en lugar de abrir un duplicado. Las reacciones son las que deciden qué se hace primero.
- Para cualquier cosa más grande que un arreglo pequeño (un perfil de control nuevo, soporte para otro sistema operativo, un cambio de UI), abre primero un issue para acordar el enfoque antes de escribir código.
- **Problemas de seguridad:** no abras un issue público. Repórtalos en privado desde la pestaña **Security** del repositorio → **Report a vulnerability**. El instalador agrega una regla de sudoers y un daemon que corre como root, así que esto importa.

## Reportar un bug

Incluye:

- Modelo de Steam Deck (LCD u OLED) y versión de SteamOS (**`STEAM` → Settings → System**)
- Canal del cliente de Steam (Stable, Beta o Preview)
- PC: versión de Windows y adaptador Bluetooth (integrado o dongle USB, y el modelo si lo sabes)
- Cuándo instalaste o actualizaste Deck Controller por última vez
- Qué hiciste, qué esperabas y qué pasó en realidad
- Logs del Steam Deck (Modo Escritorio → Konsole):

```bash
systemctl --user status deck-controller.service --no-pager
journalctl --user -u deck-controller.service -b --no-pager | tail -n 200
```

El servicio también escribe `~/.config/deck-controller/service.log`. Para problemas de Bluetooth o de controles, activa los logs de depuración, apaga y vuelve a encender Modo control y reproduce el problema:

```bash
sudo touch /run/sdcd-debug   # se borra al reiniciar
```

Para problemas con las portadas de juegos, adjunta `%LOCALAPPDATA%\DeckController\sync.log` de la PC.

Los logs incluyen direcciones MAC de Bluetooth y nombres de dispositivos. Cámbialos por `XX:XX:...` si lo prefieres.

## Proponer una función

Describe el problema que resuelve y cómo la usarías, no solo la solución. Una función por issue.

## Etiquetas

Cada issue lleva una etiqueta de **tipo** y una o más de **área**.

| Tipo | Significado |
| --- | --- |
| `bug` | Algo no funciona |
| `enhancement` | Función nueva o mejora |
| `question` | Se necesita ayuda o información |
| `documentation` | README o documentación |

| Área | Cubre |
| --- | --- |
| `area: controller` | Botones, sticks, trackpads, giroscopio, vibración, perfiles de control |
| `area: bluetooth` | Emparejamiento, conexión, latencia, varias PCs |
| `area: gaming-mode-ui` | Opciones en Quick Settings y Settings → Bluetooth, traducciones |
| `area: dimmed-screen` | Pantalla atenuada, anillo de batería, portadas, ahorro de energía |
| `area: windows` | El lado de Windows y la app de portadas |
| `area: installer` | Instalación, desinstalación, sobrevivir a las actualizaciones de SteamOS |
| `area: second-screen` | Usar la pantalla y la pantalla táctil del Deck en Modo control |
| `area: platform-support` | Equipos distintos de Windows, y sistemas operativos del Deck distintos de SteamOS |

`good first issue` y `help wanted` marcan buenos lugares para empezar.

## Entorno de desarrollo

Todo corre en el Steam Deck. Necesitas una contraseña de SteamOS (`passwd` en Konsole) y una PC con Bluetooth para probar el emparejamiento.

```bash
git clone https://github.com/<tu-usuario>/deck-controller.git
cd deck-controller
./install.sh
```

Cuando ejecutas `install.sh` desde un clon, instala la carpeta `src/` que tiene al lado, así que vuelve a ejecutar `./install.sh` después de cada cambio. Sigue el log del servicio mientras pruebas:

```bash
journalctl --user -u deck-controller.service -f
```

Para probar una rama de tu fork igual que la instalan los usuarios:

```bash
curl -fsSL https://raw.githubusercontent.com/<tu-usuario>/deck-controller/<rama>/install.sh | DECK_CONTROLLER_REPO=<tu-usuario>/deck-controller DECK_CONTROLLER_BRANCH=<rama> bash
```

### Estructura del proyecto

| Ruta | Qué es |
| --- | --- |
| `src/daemon/` | Daemon de root, se instala en `/var/lib/deck-controller`. Convierte el Deck en un dispositivo HID Bluetooth (`sdcd/bluez.py`, `sdcd/hid.py`), lee los controles integrados (`sdcd/deck.py`), tiene los perfiles de control (`sdcd/profiles/`), el modo por cable USB (`sdcd/usb.py`) y el ahorro de energía (`power.py`). `run_daemon.py` es el único punto de entrada que permite sudo. |
| `src/ui/service.py` | `deck-controller.service`. Agrega las opciones a Gaming Mode mediante el depurador CEF local de Steam, dibuja la pantalla atenuada y sirve la API local en el puerto `17892`. |
| `src/ui/app.py` | App GTK4 opcional para Modo Escritorio. |
| `src/ui/i18n.py` | Textos de la UI en los 31 idiomas de SteamOS. |
| `windows/` | Sincronización opcional de portadas en Windows: instalador, desinstalador y `DeckControllerCoverSync.pyw`. |
| `install.sh`, `uninstall.sh` | Instalador y desinstalador para el Steam Deck. |

## Reglas para cambios de código

- **Solo la biblioteca estándar.** El código de `src/` corre con `/usr/bin/python3 -I` de SteamOS en un sistema de solo lectura, así que no hay paquetes de pip. Aparte de la biblioteca estándar, usa solo lo que SteamOS ya trae (`dbus`, `gi`, `cairo`). La app de Windows también usa solo la biblioteca estándar.
- **Sin Decky Loader.** El proyecto funciona sin cargadores de plugins. No agregues una dependencia de uno.
- **Sobrevivir a las actualizaciones de SteamOS.** Escribe solo en `/var`, `/home` y `/run`. SteamOS descarta los cambios en `/etc` al actualizarse. Si de verdad hace falta un archivo en `/etc`, agrégalo a `/etc/atomic-update.conf.d/deck-controller.conf`, como hace el instalador con la regla de sudoers.
- **Mantener mínimo el acceso de root.** La regla de sudoers solo permite `run_daemon.py` con `--restore`, `--profile` y `--forget`. Las acciones nuevas de root pasan por `run_daemon.py` con argumentos validados. No amplíes la regla de sudoers ni ejecutes otros comandos como root. Los pull requests que tocan la regla de sudoers o el código de root se revisan con más cuidado.
- **Mantener cerrada la red.** El servicio escucha en el puerto `17892`, pero a otros equipos solo les responde en las rutas que usa la sincronización de portadas de Windows (`NETWORK_ROUTES` en `src/ui/service.py`). Las rutas nuevas son solo para el Deck por defecto. Agrega una ruta a `NETWORK_ROUTES` solo si algo fuera del Deck la necesita.
- **Instalar y desinstalar van juntos.** Todo lo que agrega `install.sh` lo borra `uninstall.sh`, y aparece en la sección de desinstalación de los dos README.
- **Siempre devolver el Deck.** Salir de Modo control (con el switch, manteniendo `⋯` 2 segundos o cuando se detiene el servicio) debe restaurar la configuración de Bluetooth y de energía.
- **Traducir los textos de la UI.** Los textos nuevos de Gaming Mode van en `CEF_I18N` dentro de `src/ui/i18n.py`, y la clave debe existir en todos los idiomas, porque una clave faltante se muestra vacía. Si no puedes traducir, copia el texto en inglés y dilo en el pull request.
- **Respetar los finales de línea.** `.gitattributes` mantiene los `.sh`, `.py` y `.pyw` en LF y los `.ps1` en CRLF.
- **Seguir el estilo del código que lo rodea.** Sangría de 4 espacios, type hints donde el archivo ya los usa y comentarios que expliquen el porqué, no el qué.

## Probar tu cambio

Todavía no hay pruebas automáticas, así que di en el pull request qué probaste en hardware real. Antes de abrirlo, revisa que el Python siga compilando:

```bash
python3 -m py_compile src/daemon/run_daemon.py src/daemon/power.py src/daemon/sdcd/*.py src/daemon/sdcd/profiles/*.py src/ui/*.py
```

Para cambios en el daemon, el servicio o el instalador, prueba al menos:

- [ ] Una instalación limpia y una instalación encima de una versión existente
- [ ] Encender Modo control desde Quick Settings y desde Settings → Bluetooth
- [ ] Emparejar una PC nueva y reconectar una PC que ya estaba emparejada
- [ ] Mantener `⋯` 2 segundos sale, y el Bluetooth normal del Deck funciona después (con audífonos, por ejemplo)
- [ ] `uninstall.sh` no deja nada
- [ ] Para cambios de UI: una captura de pantalla y una prueba en un idioma de derecha a izquierda (árabe) si cambió el diseño

## Pull requests

- Haz un fork del repositorio, crea una rama desde `main` y mantén un solo tema por pull request.
- Escribe los títulos de los commits en imperativo y en inglés, como el historial: `Fix Windows re-pairing after sleep`, `Add DualSense rumble`.
- En la descripción, di qué cambió, por qué y cómo lo probaste (modelo de Deck, versión de SteamOS, versión de Windows). Agrega `Closes #123` si arregla un issue.
- Cuando cambie algo que ven los usuarios, actualiza `README.md` y `README.es.md`. Si no puedes escribir en uno de los dos idiomas, dilo y el maintainer lo traduce.
- Mantén los pull requests lo bastante pequeños para revisarlos. Los grandes sin un issue acordado antes pueden cerrarse.

## Licencia

Al contribuir, aceptas que tus contribuciones se publiquen bajo la [licencia MIT](LICENSE).
