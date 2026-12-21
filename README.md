# rekordbox-folder-sync

Sincronización entre las playlists de **rekordbox 6/7** y carpetas del
explorador de Windows.

Las playlists de una carpeta de rekordbox (por ejemplo **Genres**) se mantienen iguales
que las carpetas del mismo nombre dentro de una ruta del disco:

    D:\Musica\Playlists\Techno      ↔   rekordbox › Genres › Techno
    D:\Musica\Playlists\Tech House  ↔   rekordbox › Genres › Tech House
    D:\Musica\Playlists\Otra        (sin playlist en Genres → se ignora)

Todo lo demás (otras playlists de rekordbox y carpetas sin playlist) no se toca.

## La idea: todo se hace desde rekordbox

El objetivo es **organizar la música solo desde rekordbox y olvidarse de las carpetas
de Windows**. Ya no hace falta mantener dos sitios a mano: lo que haces en rekordbox
se refleja en las carpetas.

En el día a día solo usas el explorador para una cosa: **meter música nueva**. Copias
el archivo en la carpeta de su género y, la próxima vez que abras rekordbox, ya está
importado y en su playlist. A partir de ahí, todo lo demás se hace en rekordbox:

- **Quitar un track** de una playlist → su archivo sale de la carpeta.
- **Borrar una playlist** → su carpeta se vacía.
- **Crear una playlist** → aparece su carpeta, lista para recibir música.

Las carpetas quedan siempre ordenadas igual que tus playlists, sin que tengas que
tocarlas.

## Qué sincroniza

La regla: **desde el explorador solo se añade; los borrados solo se hacen desde
rekordbox.**

> **¿Por qué los borrados solo funcionan desde rekordbox?** Porque una playlist guarda
> trabajo que no está en los archivos: hot cues, rejillas, memorias… Si borras algo por
> error en el explorador, el proyecto no lo replica en rekordbox: así nunca pierdes ese
> trabajo y puedes recuperar el archivo o la carpeta de la Papelera de reciclaje.

**En el explorador**

| Haces esto…                                   | …y pasa esto en rekordbox                           |
|-----------------------------------------------|-----------------------------------------------------|
| Copias un archivo a `Playlists\Techno`        | se importa (con sus etiquetas) y se añade a la playlist Techno |
| Renombras o mueves un archivo                 | se conserva el track (cues, análisis…) y se corrige su ruta; si lo mueves a otra carpeta, se añade también a esa playlist |
| Borras un archivo de `Playlists\Techno`       | nada: el track sigue en la playlist (aparecerá como no encontrado hasta que recuperes el archivo) |
| Borras la carpeta `Playlists\Techno`          | nada: la playlist se mantiene; si recuperas la carpeta, todo sigue igual |
| Creas una carpeta sin playlist en Genres      | nada: se ignora                                     |

**En rekordbox**

| Haces esto…                                   | …y pasa esto en el explorador                       |
|-----------------------------------------------|-----------------------------------------------------|
| Copias un track de otra playlist de Genres a Techno | aparece también en `Playlists\Techno` (un enlace al mismo archivo: no ocupa espacio extra) |
| Añades a Techno un track que no está en ninguna carpeta de Genres | nada: funciona como siempre en rekordbox |
| Quitas un track de la playlist Techno         | si su archivo está en `Playlists\Techno`, va a `_papelera`; si también está en otra carpeta, rekordbox pasa a usar esa |
| Borras una playlist de Genres                 | su carpeta se vacía y va a `_papelera`              |
| Creas una playlist dentro de Genres           | se crea su carpeta (vacía)                          |

Al copiar un track a otra playlist se crea un *hard link*: el mismo archivo con dos
nombres, uno en cada carpeta. Ocupa espacio una sola vez y rekordbox lo sigue viendo
como un único track, con sus cues y su rejilla. Si después lo quitas de la playlist
original (aunque sea en la misma sesión), el archivo queda en la carpeta nueva y
rekordbox apunta a él. Los hard links solo funcionan dentro del mismo disco.

Una subcarpeta dentro de otra (`Playlists\House\Deep`) corresponde a una carpeta de
playlists en rekordbox.

Los archivos se identifican por su identificador NTFS, no por el nombre, así que
renombrar o mover un archivo no lo reimporta. Los cambios se detectan comparando cada
lado con el estado de la última sincronización (`estado.json`).

## Cómo funciona

rekordbox guarda las playlists en `master.db`, una base SQLite cifrada que se lee y se
escribe con [pyrekordbox](https://github.com/dylanljones/pyrekordbox). Como rekordbox
mantiene la base abierta mientras se ejecuta, el lanzador `Rekordbox-Sync.ps1`:

1. sincroniza antes de abrir rekordbox,
2. abre rekordbox y espera a que lo cierres,
3. vuelve a sincronizar al cerrarlo.

Nunca se escribe en la base con rekordbox abierto.

## Instalación

Requisitos: Windows, rekordbox 6 o 7 y Python 3.10 o superior.

    winget install --id Python.Python.3.12 --scope user
    python -m pip install -r requirements.txt

Copia la configuración de ejemplo y ajústala:

    Copy-Item config.example.json config.json

Prueba sin cambiar nada (con rekordbox cerrado):

    python sync_rekordbox.py --simular

Crea el acceso directo **Rekordbox (sync)** en el Escritorio y úsalo en lugar del
de rekordbox:

    powershell -ExecutionPolicy Bypass -File crear-acceso-directo.ps1

## Configuración (`config.json`)

| Clave | Descripción |
|---|---|
| `carpeta_raiz` | Carpeta del explorador que se sincroniza. |
| `carpeta_rekordbox` | Carpeta de playlists de rekordbox (en la raíz) que le corresponde. Se crea si no existe. |
| `crear_playlists_desde_carpetas` | `false`: solo cuentan las playlists que ya existen; una carpeta sin playlist se ignora. `true`: se crea la playlist. |
| `excluir` | Playlists (y sus carpetas) que no se sincronizan. |
| `rekordbox_exe` | Ruta de `rekordbox.exe`, para el lanzador. |
| `papelera`, `biblioteca` | Nombres de las carpetas `_papelera` y `_biblioteca` dentro de `carpeta_raiz`. |
| `extensiones` | Tipos de archivo de audio que se tienen en cuenta. |

Las carpetas que empiezan por `_` o `.` se ignoran.

## Seguridad

- **No se borra nada de verdad.** Lo que sale de una carpeta va a `_papelera`;
  vacíala cuando quieras. Si un track quitado sigue en otras playlists de rekordbox,
  se guarda en `_biblioteca` para no romperlo.
- Antes de cada sincronización se copia `master.db` en `copias_seguridad\` (las 15
  últimas). Para restaurar una: cierra rekordbox y copia esos archivos a
  `%APPDATA%\Pioneer\rekordbox\`.
- Los archivos solo se mueven después de que la base se haya guardado bien.
- La primera sincronización no borra nada: une lo que haya en los dos lados.

## Comandos

    python sync_rekordbox.py --simular              # muestra los cambios sin aplicarlos
    python sync_rekordbox.py                        # sincroniza (rekordbox cerrado)
    python sync_rekordbox.py --completar-etiquetas  # rellena tracks importados sin etiquetas

Todo queda registrado en `sync.log`.

## Limitaciones

- Un archivo nuevo entra con sus etiquetas (título, artista, álbum, género, sello,
  año, comentario, nº de pista, remixer, compositor, ISRC), pero sin analizar: en
  rekordbox, selecciónalo y usa *Analizar* para tener BPM, tonalidad y forma de onda.
- Los cambios hechos con rekordbox abierto se sincronizan al cerrarlo.
- Las smart playlists se ignoran.
- Probado con rekordbox 6.8.4. Tras actualizar rekordbox, ejecuta primero `--simular`.

## Aviso

Proyecto no oficial, sin relación con AlphaTheta ni Pioneer DJ. Modifica la base de
datos de rekordbox: usa `--simular` antes y conserva las copias de seguridad.
