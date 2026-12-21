"""
Sincronización entre carpetas de Windows y playlists de rekordbox 6/7.

Cada subcarpeta de `carpeta_raiz` corresponde a la playlist del mismo nombre dentro
de la carpeta `carpeta_rekordbox` de rekordbox (las subcarpetas anidadas corresponden
a carpetas de playlists). Los cambios se detectan comparando cada lado con el estado
de la última sincronización, guardado en estado.json.

Regla: desde el explorador solo se AÑADE; los BORRADOS solo se hacen desde rekordbox.

  * archivo nuevo en una carpeta        -> se importa y se añade a la playlist
  * archivo renombrado o movido         -> rekordbox corrige la ruta
  * archivo borrado de una carpeta      -> nada (el track sigue en la playlist)
  * carpeta borrada                     -> nada (la playlist se mantiene)
  * carpeta sin playlist con su nombre  -> se ignora (salvo crear_playlists_desde_carpetas)
  * track añadido a una playlist        -> si su archivo está en otra carpeta sincronizada,
                                           se enlaza también en esta (hard link); si no, nada
  * track quitado de una playlist       -> su archivo sale de la carpeta (a _papelera)
  * playlist borrada                    -> su carpeta se vacía (a _papelera)
  * playlist nueva                      -> se crea su carpeta (vacía)

Los archivos se identifican por su identificador NTFS (no por el nombre), así que
renombrar o mover un archivo entre carpetas no lo reimporta. Un hard link es el
mismo archivo con otro nombre: no ocupa espacio extra y rekordbox lo ve como el
mismo track.

Primero se hacen todas las altas (incluidos los enlaces) y después todas las bajas.
Así, copiar un track a otra playlist y quitarlo de la original en la misma sesión
deja el archivo en la carpeta nueva y rekordbox apuntando a él.

Nunca escribe en la base de datos con rekordbox abierto y hace copia de seguridad
de master.db antes de cada sincronización.
"""

from __future__ import annotations

import argparse
import datetime as dt
import functools
import json
import logging
import os
import shutil
import sys
import warnings
from pathlib import Path

warnings.filterwarnings("ignore", category=DeprecationWarning)

AQUI = Path(__file__).resolve().parent
log = logging.getLogger("sync")

PLAYLIST, CARPETA, SMART = 0, 1, 4
MAX_BACKUPS = 15


# ---------------------------------------------------------------- utilidades

def norm(p) -> str:
    """Ruta normalizada para comparar (Windows no distingue mayúsculas)."""
    return os.path.normcase(os.path.normpath(str(p)))


def file_key(p) -> str | None:
    """Identificador único del archivo en disco (volumen + índice NTFS).
    Dos hard links del mismo archivo tienen la misma clave."""
    try:
        st = os.stat(p)
    except OSError:
        return None
    return f"{st.st_dev}:{st.st_ino}"


def nombre_libre(carpeta: Path, nombre: str, reservados: set = frozenset()) -> Path:
    destino = carpeta / nombre
    base, ext = os.path.splitext(nombre)
    n = 2
    while destino.exists() or norm(destino) in reservados:
        destino = carpeta / f"{base} ({n}){ext}"
        n += 1
    return destino


# Campo → nombres de la etiqueta en ID3 (MP3/AIFF/WAV), Vorbis (FLAC) y MP4 (M4A)
CAMPOS_ETIQUETA = {
    "title":       ("TIT2", "title", "\xa9nam"),
    "artist":      ("TPE1", "artist", "\xa9ART"),
    "album":       ("TALB", "album", "\xa9alb"),
    "albumartist": ("TPE2", "albumartist", "aART"),
    "genre":       ("TCON", "genre", "\xa9gen"),
    "label":       ("TPUB", "organization", "----:com.apple.iTunes:LABEL"),
    "label2":      ("TXXX:LABEL", "label", "----:com.apple.iTunes:label"),
    "date":        ("TDRC", "date", "\xa9day"),
    "year":        ("TYER", "year", "----:com.apple.iTunes:YEAR"),
    "comment":     ("COMM", "comment", "\xa9cmt"),
    "track":       ("TRCK", "tracknumber", "trkn"),
    "remixer":     ("TPE4", "remixer", "----:com.apple.iTunes:REMIXER"),
    "composer":    ("TCOM", "composer", "\xa9wrt"),
    "isrc":        ("TSRC", "isrc", "----:com.apple.iTunes:ISRC"),
}


def _texto(valor) -> str | None:
    """Convierte el valor de una etiqueta (frame ID3, lista, bytes, tupla) en texto."""
    if valor is None:
        return None
    if hasattr(valor, "text"):  # frame ID3
        valor = valor.text
    if isinstance(valor, (list, tuple)):
        if not valor:
            return None
        valor = valor[0]
    if isinstance(valor, tuple):  # trkn de MP4: (número, total)
        valor = valor[0]
    if isinstance(valor, bytes):
        valor = valor.decode("utf-8", "replace")
    s = str(valor).strip().strip("\x00")
    return s or None


def leer_etiquetas(path: Path) -> dict:
    """Lee las etiquetas del archivo: {'title': ..., 'artist': ..., ...}."""
    try:
        import mutagen

        f = mutagen.File(path)
    except Exception as e:
        log.warning(f"  no se pudieron leer las etiquetas de {path.name}: {e}")
        return {}
    tags = getattr(f, "tags", None) if f else None
    if not tags:
        return {}
    out = {}
    for campo, nombres in CAMPOS_ETIQUETA.items():
        for n in nombres:
            if n == "COMM":  # en ID3 el comentario puede llevar idioma/descripción
                valores = [v for k, v in tags.items() if k.startswith("COMM")]
                v = _texto(valores[0]) if valores else None
            else:
                try:
                    v = _texto(tags.get(n)) if hasattr(tags, "get") else None
                except Exception:
                    v = None
            if v:
                out[campo] = v
                break
    if "label" not in out and "label2" in out:
        out["label"] = out["label2"]
    out.pop("label2", None)
    return out


# ---------------------------------------------------------------- sincronizador

class Sync:
    def __init__(self, cfg: dict, db, dry: bool, estado_path: Path):
        self.cfg = cfg
        self.db = db
        self.dry = dry
        self.estado_path = estado_path
        self.raiz = Path(cfg["carpeta_raiz"])
        self.exts = {e.lower() for e in cfg["extensiones"]}
        self.papelera = self.raiz / cfg.get("papelera", "_papelera")
        self.biblioteca = self.raiz / cfg.get("biblioteca", "_biblioteca")
        self.crear_desde_carpetas = bool(cfg.get("crear_playlists_desde_carpetas", False))
        self.excluir = {e.strip("/\\").replace("\\", "/").lower() for e in cfg.get("excluir", [])}
        self.cambios = 0
        self.guardar_anlz = True
        self.pendientes: list = []
        self.reservados: set = set()
        self.bajas: list = []  # retiradas que se hacen después de todas las altas
        self.en_carpetas: dict = {}  # clave de archivo -> ruta en una carpeta sincronizada

        self.estado = {"nodos": {}}
        if estado_path.exists():
            self.estado = json.loads(estado_path.read_text(encoding="utf-8"))
        self.estado_nuevo: dict = {"nodos": {}}

    # ---------- registro de acciones
    def accion(self, msg: str):
        self.cambios += 1
        log.info(("[SIMULACIÓN] " if self.dry else "") + msg)

    # ---------- lectura de rekordbox
    def carpeta_rb_raiz(self):
        nombre = self.cfg["carpeta_rekordbox"]
        q = self.db.get_playlist(ParentID="root", Name=nombre).all()
        q = [p for p in q if p.Attribute == CARPETA]
        if q:
            return q[0]
        self.accion(f"Crear carpeta de playlists '{nombre}' en rekordbox")
        return self.db.create_playlist_folder(nombre)

    def arbol_rb(self, raiz_pl) -> dict:
        """{'Genres/Techno': playlist} bajo la carpeta sincronizada."""
        out = {}

        def recorrer(pl, prefijo):
            hijos = sorted(self.db.get_playlist(ParentID=pl.ID).all(), key=lambda p: p.Seq or 0)
            vistos = set()
            for h in hijos:
                if h.Attribute == SMART:
                    continue
                clave = f"{prefijo}/{h.Name}" if prefijo else h.Name
                if clave.lower() in self.excluir:
                    continue
                if clave.lower() in vistos:
                    log.warning(f"Hay dos playlists llamadas '{clave}'; se ignora la segunda")
                    continue
                vistos.add(clave.lower())
                out[clave] = h
                if h.Attribute == CARPETA:
                    recorrer(h, clave)

        recorrer(raiz_pl, "")
        return out

    # ---------- lectura del disco
    def ignorar(self, nombre: str) -> bool:
        return nombre.startswith(("_", "."))

    def excluido(self, p: Path) -> bool:
        return Path(p).relative_to(self.raiz).as_posix().lower() in self.excluir

    def arbol_disco(self) -> dict:
        """{'Genres/Techno': {'tipo':..., 'archivos': {clave: Path}}}"""
        out = {}
        for dirpath, dirnames, filenames in os.walk(self.raiz):
            dirnames[:] = sorted(d for d in dirnames if not self.ignorar(d) and not self.excluido(Path(dirpath) / d))
            rel = Path(dirpath).relative_to(self.raiz)
            if rel == Path("."):
                continue
            clave = rel.as_posix()
            if clave.lower() in self.excluir:
                dirnames[:] = []
                continue
            archivos = {}
            for f in sorted(filenames):
                p = Path(dirpath) / f
                if p.suffix.lower() in self.exts:
                    k = file_key(p)
                    if k and k not in archivos:
                        archivos[k] = p
            tipo = CARPETA if dirnames else PLAYLIST
            if tipo == CARPETA and archivos:
                log.warning(
                    f"'{clave}' tiene subcarpetas y también audio: se trata como carpeta "
                    f"de playlists y se ignoran sus {len(archivos)} archivos sueltos"
                )
            out[clave] = {"tipo": tipo, "archivos": archivos if tipo == PLAYLIST else {}}
        return out

    # ---------- operaciones en disco
    # Los movimientos a _papelera/_biblioteca se encolan y solo se ejecutan después
    # de guardar la base de datos: si algo falla antes, el disco queda intacto.
    def mover_a(self, origen: Path, base: Path, subcarpeta: str) -> Path:
        destino = nombre_libre(base / subcarpeta, origen.name, self.reservados)
        self.reservados.add(norm(destino))
        self.pendientes.append(("archivo", origen, destino))
        return destino

    def ejecutar_pendientes(self):
        for tipo, origen, destino in self.pendientes:
            try:
                if tipo == "archivo":
                    if origen.exists():
                        destino.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(origen), str(destino))
                elif tipo == "carpeta" and origen.exists():
                    if any(r.is_file() for r in origen.rglob("*")):
                        d = nombre_libre(self.papelera / destino, origen.name)
                        d.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(origen), str(d))
                    else:
                        shutil.rmtree(origen, ignore_errors=True)
            except OSError as e:
                log.error(f"No se pudo mover {origen}: {e}")

    def cambiar_ruta(self, content, nueva: Path):
        """Cambia la ruta del track en rekordbox. Si el track tiene análisis (ANLZ),
        pyrekordbox actualiza también esos archivos; si no los tiene (p. ej. recién
        importado y sin analizar) se cambia solo la base de datos."""
        if self.guardar_anlz:
            try:
                self.db.update_content_path(content, str(nueva), save=True, check_path=False, commit=False)
                return
            except Exception as e:  # sin ANLZ o ANLZ ilegible: se cambia solo la base
                log.debug(f"ANLZ no actualizado para {content.ID}: {e}")
        posix = Path(nueva).as_posix()
        if content.OrgFolderPath and norm(content.OrgFolderPath) == norm(content.FolderPath):
            content.OrgFolderPath = posix
        content.FolderPath = posix
        content.FileNameL = Path(nueva).name

    def actualizar_ruta(self, content, nueva: Path):
        log.info(f"  rekordbox: ruta de '{content.Title}' → {nueva}")
        self.indice_ruta.pop(norm(content.FolderPath), None)
        if not self.dry:
            self.cambiar_ruta(content, nueva)
        self.indice_ruta[norm(nueva)] = content

    # ---------- proceso principal
    def ejecutar(self):
        if not self.raiz.is_dir():
            raise SystemExit(f"No existe la carpeta raíz: {self.raiz}")

        raiz_pl = self.carpeta_rb_raiz()
        rb = self.arbol_rb(raiz_pl)
        disco = self.arbol_disco()
        previo = self.estado.get("nodos", {})

        # Índices de la colección: ruta → content y clave de archivo → content
        self.contents = {str(c.ID): c for c in self.db.get_content().all()}
        self.indice_ruta = {norm(c.FolderPath): c for c in self.contents.values() if c.FolderPath}
        self.indice_clave = {}
        for c in self.contents.values():
            k = file_key(c.FolderPath) if c.FolderPath else None
            if k:
                self.indice_clave.setdefault(k, c)
        # Las claves guardadas en el estado ayudan a reconocer archivos renombrados/movidos
        for nodo in previo.values():
            for cid, t in nodo.get("tracks", {}).items():
                if cid in self.contents:
                    self.indice_clave.setdefault(t["clave"], self.contents[cid])

        # Primero se decide qué carpetas participan (las que no, se quitan de `disco`)
        # y solo entonces se buscan archivos movidos/renombrados dentro de ellas.
        self.reconciliar_estructura(rb, disco, previo, raiz_pl)
        self.reparar_rutas(disco)

        pares = []
        for clave in sorted(set(rb) & set(disco)):
            pl = rb[clave]
            if pl.Attribute == PLAYLIST and disco[clave]["tipo"] == PLAYLIST:
                pares.append(clave)
                for k, p in disco[clave]["archivos"].items():
                    self.en_carpetas.setdefault(k, p)
            elif pl.Attribute == CARPETA and disco[clave]["tipo"] == CARPETA:
                self.estado_nuevo["nodos"][clave] = {"tipo": "carpeta"}
            else:
                log.warning(
                    f"'{clave}' es playlist en un lado y carpeta en el otro; no se sincroniza"
                )

        # Altas en todas las playlists; las bajas quedan en self.bajas
        for clave in pares:
            self.sync_playlist(clave, rb[clave], disco[clave]["archivos"], previo.get(clave, {}))
        # Bajas, con el estado nuevo ya completo (así se encuentran los enlaces recién hechos)
        for baja in self.bajas:
            baja()

    def enlazar(self, origen: Path, carpeta: Path) -> Path | None:
        """Crea un hard link de `origen` dentro de `carpeta`. Devuelve la ruta creada."""
        destino = nombre_libre(carpeta, origen.name, self.reservados)
        self.reservados.add(norm(destino))
        if self.dry:
            return destino
        try:
            carpeta.mkdir(parents=True, exist_ok=True)
            os.link(origen, destino)
        except OSError as e:
            log.warning(f"  no se pudo enlazar {origen.name} en '{carpeta.name}': {e}")
            return None
        return destino

    def reparar_rutas(self, disco: dict):
        """Si un track de rekordbox apunta a un archivo que ya no existe, pero ese mismo
        archivo (misma clave NTFS) está en otra ruta del árbol, se corrige la ruta."""
        en_disco = {}
        for nodo in disco.values():
            for k, p in nodo["archivos"].items():
                en_disco.setdefault(k, p)
        for k, p in en_disco.items():
            c = self.indice_clave.get(k)
            if c and c.FolderPath and not os.path.exists(c.FolderPath):
                self.accion(f"Archivo movido o renombrado: '{c.Title}'")
                self.actualizar_ruta(c, p)

    def reconciliar_estructura(self, rb: dict, disco: dict, previo: dict, raiz_pl):
        borrados: list[str] = []

        def dentro_de_borrado(clave):
            return any(clave.startswith(b + "/") for b in borrados)

        for clave in sorted(set(rb) | set(disco), key=lambda c: (c.count("/"), c.lower())):
            if dentro_de_borrado(clave):
                continue
            en_rb, en_disco, antes = clave in rb, clave in disco, clave in previo
            if en_rb and en_disco:
                continue

            padre_clave, _, nombre = clave.rpartition("/")
            if en_disco and not en_rb:
                if antes:
                    # La playlist se borró en rekordbox → se borra la carpeta
                    self.borrar_carpeta(clave, disco[clave], previo[clave])
                    borrados.append(clave)
                    disco.pop(clave)
                elif not self.crear_desde_carpetas:
                    # Carpeta sin playlist con su nombre en rekordbox: no se toca
                    log.info(f"Se ignora la carpeta '{clave}' (no hay playlist con ese nombre en "
                             f"'{self.cfg['carpeta_rekordbox']}')")
                    borrados.append(clave)  # se excluye junto con sus subcarpetas
                    disco.pop(clave)
                else:
                    padre = rb.get(padre_clave, raiz_pl) if padre_clave else raiz_pl
                    if disco[clave]["tipo"] == CARPETA:
                        self.accion(f"Crear carpeta de playlists '{clave}' en rekordbox")
                        rb[clave] = self.db.create_playlist_folder(nombre, parent=padre)
                    else:
                        self.accion(f"Crear playlist '{clave}' en rekordbox")
                        rb[clave] = self.db.create_playlist(nombre, parent=padre)
            elif en_rb and not en_disco:
                if antes:
                    # La carpeta se borró en el explorador. Los borrados solo se hacen
                    # desde rekordbox: la playlist (con sus cues y rejillas) se mantiene
                    # y se conserva su registro por si la carpeta se recupera.
                    log.warning(
                        f"La carpeta '{clave}' no existe; la playlist se mantiene en rekordbox. "
                        f"Si fue un accidente, recupérala de la Papelera de reciclaje."
                    )
                    for k, v in previo.items():
                        if k == clave or k.startswith(clave + "/"):
                            self.estado_nuevo["nodos"][k] = v
                    borrados.append(clave)  # se omite este nodo y sus subcarpetas
                    rb.pop(clave)
                else:
                    self.accion(f"Crear carpeta '{clave}'")
                    if not self.dry:
                        (self.raiz / clave).mkdir(parents=True, exist_ok=True)
                    tipo = CARPETA if rb[clave].Attribute == CARPETA else PLAYLIST
                    disco[clave] = {"tipo": tipo, "archivos": {}}

        for b in borrados:
            for k in [k for k in rb if k.startswith(b + "/")]:
                rb.pop(k)
            for k in [k for k in disco if k.startswith(b + "/")]:
                disco.pop(k)

    def borrar_carpeta(self, clave: str, nodo_disco: dict, nodo_previo: dict):
        self.accion(f"La playlist '{clave}' ya no existe en rekordbox: se vacía su carpeta")
        ruta = self.raiz / clave
        # Se hace junto con las demás bajas, después de las altas: si un track de esta
        # playlist se copió a otra, primero se enlaza allí y luego se quita de aquí.
        # Sus archivos siguen sirviendo de origen para copiar a otras playlists
        for k, p in (nodo_disco or {}).get("archivos", {}).items():
            self.en_carpetas.setdefault(k, p)
        # Primero cada track con la lógica normal (protege los que rekordbox sigue usando)
        for cid, t in nodo_previo.get("tracks", {}).items():
            p = nodo_disco["archivos"].get(t["clave"]) if nodo_disco else None
            if p:
                self.bajas.append(functools.partial(self.retirar_archivo, cid, p, clave))
        # Lo que quede (otros archivos, subcarpetas) va entero a la papelera
        self.bajas.append(functools.partial(
            self.pendientes.append, ("carpeta", ruta, Path(clave).parent)))

    def retirar_archivo(self, cid: str, p: Path, clave_nodo: str):
        """Quita un archivo de una carpeta sincronizada sin romper rekordbox."""
        c = self.contents.get(cid)
        es_canonico = c is not None and norm(c.FolderPath) == norm(p)
        if not es_canonico:
            # No es el archivo al que apunta rekordbox (p. ej. una copia o un hard link):
            # se puede quitar sin afectar a rekordbox
            destino = self.mover_a(p, self.papelera, clave_nodo)
            log.info(f"  → {destino}")
            return

        # Es el archivo al que apunta rekordbox. ¿Hay otro enlace en otra carpeta?
        clave_arch = file_key(p)
        for k, nodo in self.estado_nuevo["nodos"].items():
            t = nodo.get("tracks", {}).get(cid)
            if t and k != clave_nodo and not t.get("falta"):
                otra = self.raiz / k / t["archivo"]
                # En simulación el enlace recién "creado" no existe: cuenta como reservado
                existe = otra.exists() or (self.dry and norm(otra) in self.reservados)
                if existe and norm(otra) != norm(p):
                    self.actualizar_ruta(c, otra)
                    destino = self.mover_a(p, self.papelera, clave_nodo)
                    log.info(f"  → {destino}")
                    return
        for k, nodo in self.estado.get("nodos", {}).items():
            t = nodo.get("tracks", {}).get(cid)
            if t and k != clave_nodo:
                otra = self.raiz / k / t["archivo"]
                if otra.exists() and norm(otra) != norm(p) and file_key(otra) == clave_arch:
                    self.actualizar_ruta(c, otra)
                    destino = self.mover_a(p, self.papelera, clave_nodo)
                    log.info(f"  → {destino}")
                    return

        # Es la única copia. Si rekordbox lo usa en otras playlists, se guarda en _biblioteca.
        usado = self.db.get_playlist_songs(ContentID=c.ID).count() > 0
        base = self.biblioteca if usado else self.papelera
        destino = self.mover_a(p, base, clave_nodo)
        if usado:
            log.info(f"  sigue en otras playlists de rekordbox: se guarda en {destino}")
        else:
            log.info(f"  → {destino}")
        if not self.dry:
            self.cambiar_ruta(c, destino)

    # ---------- importación con etiquetas
    def _recargar(self, obj, getter):
        """pyrekordbox crea los IDs como número, pero la base los usa como texto;
        mezclar ambos rompe la escritura. Se recarga el objeto para que sea texto."""
        oid = str(obj.ID)
        self.db.flush()
        self.db.session.expunge(obj)
        return getter(ID=oid)

    def entidad(self, tipo: str, nombre: str | None, artista=None):
        """Busca (o crea) artista / género / sello / álbum por nombre y devuelve su ID."""
        if not nombre:
            return None
        if not hasattr(self, "_cache_entidades"):
            self._cache_entidades = {}
        clave = (tipo, nombre, artista.ID if artista is not None else None)
        if clave in self._cache_entidades:
            return self._cache_entidades[clave]
        get = getattr(self.db, f"get_{tipo}")
        q = get(Name=nombre)
        if tipo == "album" and artista is not None:
            q = q.filter_by(AlbumArtistID=artista.ID)
        obj = q.first()
        if obj is None:
            if tipo == "album":
                obj = self.db.add_album(nombre, artist=artista)
            else:
                obj = getattr(self.db, f"add_{tipo}")(nombre)
            obj = self._recargar(obj, get)
        self._cache_entidades[clave] = obj
        return obj

    def aplicar_etiquetas(self, c, p: Path, solo_vacios: bool):
        """Copia las etiquetas del archivo al track. Con solo_vacios no pisa nada que
        ya tenga valor (salvo un título que sea solo el nombre del archivo)."""
        t = leer_etiquetas(p)
        if not t:
            return []
        puestos = []

        def poner(col, valor):
            if valor in (None, ""):
                return
            if solo_vacios and getattr(c, col) not in (None, "", 0):
                return
            setattr(c, col, valor)
            puestos.append(col)

        if t.get("title") and (not solo_vacios or not c.Title or c.Title == p.stem):
            c.Title = t["title"]
            puestos.append("Title")
        artista = self.entidad("artist", t.get("artist"))
        poner("ArtistID", artista.ID if artista else None)
        album_artista = self.entidad("artist", t.get("albumartist")) or artista
        album = self.entidad("album", t.get("album"), album_artista)
        poner("AlbumID", album.ID if album else None)
        genero = self.entidad("genre", t.get("genre"))
        poner("GenreID", genero.ID if genero else None)
        sello = self.entidad("label", t.get("label"))
        poner("LabelID", sello.ID if sello else None)
        remixer = self.entidad("artist", t.get("remixer"))
        poner("RemixerID", remixer.ID if remixer else None)
        compositor = self.entidad("artist", t.get("composer"))
        poner("ComposerID", compositor.ID if compositor else None)
        fecha = t.get("date") or t.get("year") or ""
        if fecha[:4].isdigit():
            poner("ReleaseYear", int(fecha[:4]))
        if len(fecha) >= 10 and fecha[4] == "-":
            poner("ReleaseDate", fecha[:10])
        poner("Commnt", t.get("comment"))
        pista = (t.get("track") or "").split("/")[0]
        if pista.isdigit():
            poner("TrackNo", int(pista))
        poner("ISRC", t.get("isrc"))
        return puestos

    def importar(self, p: Path):
        c = self.db.add_content(str(p), Title=p.stem)
        c = self._recargar(c, self.db.get_content)
        self.aplicar_etiquetas(c, p, solo_vacios=False)
        return c

    def completar_etiquetas(self):
        """Rellena los campos vacíos de los tracks que importó una versión anterior de
        este script (que solo guardaba el nombre del archivo como título)."""
        raiz_pl = self.carpeta_rb_raiz()
        for clave, pl in self.arbol_rb(raiz_pl).items():
            if pl.Attribute != PLAYLIST:
                continue
            for s in pl.Songs:
                c = s.Content
                if c is None or not c.FolderPath or not os.path.exists(c.FolderPath):
                    continue
                # Solo los que importó la versión anterior: título = nombre de archivo y sin artista
                if c.ArtistID or c.Title != Path(c.FolderPath).stem:
                    continue
                puestos = self.aplicar_etiquetas(c, Path(c.FolderPath), solo_vacios=True)
                if puestos:
                    self.accion(f"[{clave}] Etiquetas completadas en '{c.Title}': {', '.join(puestos)}")

    def sync_playlist(self, clave: str, pl, archivos: dict, nodo_previo: dict):
        previo = nodo_previo.get("tracks", {})  # cid -> {clave, archivo}
        previo_por_clave = {t["clave"]: cid for cid, t in previo.items()}

        canciones = {}  # cid -> DjmdSongPlaylist
        for s in sorted(pl.Songs, key=lambda s: s.TrackNo or 0):
            canciones.setdefault(str(s.ContentID), s)

        nuevo = {}  # cid -> {clave, archivo}
        tocados = set()

        # 1) Cambios en la carpeta
        for k, p in archivos.items():
            if k in previo_por_clave:
                cid = previo_por_clave[k]
                if cid in canciones:
                    nuevo[cid] = {"clave": k, "archivo": p.name}
                continue
            # Archivo nuevo en la carpeta
            c = self.indice_clave.get(k) or self.indice_ruta.get(norm(p))
            if c is None:
                self.accion(f"[{clave}] Importar a rekordbox: {p.name}")
                c = self.importar(p)
                self.contents[str(c.ID)] = c
                self.indice_clave[k] = c
                self.indice_ruta[norm(p)] = c
            cid = str(c.ID)
            if cid in nuevo:
                continue  # el mismo track dos veces en la carpeta
            if cid not in canciones:
                self.accion(f"[{clave}] Añadir a la playlist: {p.name}")
                canciones[cid] = self.db.add_to_playlist(pl, c)
            nuevo[cid] = {"clave": k, "archivo": p.name}
            tocados.add(cid)

        # Archivo que ya no está en la carpeta (borrado o movido en el explorador):
        # los borrados solo se hacen desde rekordbox, así que el track sigue en la
        # playlist. Se conserva su registro por si el archivo se recupera.
        for cid, t in previo.items():
            if t["clave"] not in archivos and cid in canciones and cid not in nuevo:
                if not t.get("falta"):
                    log.info(f"[{clave}] '{t['archivo']}' ya no está en la carpeta; "
                             f"se mantiene en la playlist (los borrados solo desde rekordbox)")
                nuevo[cid] = {**t, "falta": True}

        # 2) Cambios en la playlist
        # Un track añadido en rekordbox se registra si su archivo ya está en esta carpeta.
        # Si está en otra carpeta sincronizada (se copió desde otra playlist), se enlaza
        # aquí. Si está en cualquier otro sitio, no se hace nada en el explorador.
        for cid, s in canciones.items():
            if cid in nuevo:
                continue
            c = self.contents.get(cid) or s.Content
            k = file_key(c.FolderPath) if c is not None and c.FolderPath else None
            if not k:
                continue
            if k in archivos:
                nuevo[cid] = {"clave": k, "archivo": archivos[k].name}
            elif k in self.en_carpetas:
                origen = self.en_carpetas[k]
                self.accion(f"[{clave}] Copiar a la carpeta (añadido desde "
                            f"'{origen.parent.relative_to(self.raiz).as_posix()}'): {origen.name}")
                destino = self.enlazar(origen, self.raiz / clave)
                if destino:
                    nuevo[cid] = {"clave": k, "archivo": destino.name}

        # Track quitado de la playlist en rekordbox → su archivo sale de la carpeta
        # (después de las altas de todas las playlists)
        for cid, t in previo.items():
            if cid in canciones or cid in tocados:
                continue
            p = archivos.get(t["clave"])
            if p:
                def baja(cid=cid, p=p):
                    self.accion(f"[{clave}] Quitar de la carpeta (quitado de la playlist): {p.name}")
                    self.retirar_archivo(cid, p, clave)
                self.bajas.append(baja)

        self.estado_nuevo["nodos"][clave] = {"tipo": "playlist", "tracks": nuevo}

    def guardar_estado(self):
        self.estado_nuevo["ultima_sync"] = dt.datetime.now().isoformat(timespec="seconds")
        tmp = self.estado_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.estado_nuevo, indent=1, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.estado_path)


# ---------------------------------------------------------------- arranque

def copia_seguridad(db_dir: Path, destino: Path):
    marca = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    d = destino / marca
    d.mkdir(parents=True, exist_ok=True)
    for nombre in ("master.db", "master.db-wal", "master.db-shm", "masterPlaylists6.xml"):
        if (db_dir / nombre).exists():
            shutil.copy2(db_dir / nombre, d / nombre)
    viejas = sorted(p for p in destino.iterdir() if p.is_dir())
    for v in viejas[:-MAX_BACKUPS]:
        shutil.rmtree(v, ignore_errors=True)
    log.info(f"Copia de seguridad de la base de datos en {d}")


def main():
    ap = argparse.ArgumentParser(description="Sincroniza carpetas con playlists de rekordbox")
    ap.add_argument("--config", default=str(AQUI / "config.json"))
    ap.add_argument("--simular", action="store_true", help="muestra los cambios sin aplicarlos")
    ap.add_argument("--fase", default="manual", help="solo para el registro (inicio/cierre)")
    ap.add_argument("--completar-etiquetas", action="store_true",
                    help="rellena artista, género, etc. de los tracks importados sin etiquetas")
    ap.add_argument("--db", help="ruta alternativa a master.db (para pruebas)")
    ap.add_argument("--estado", help="ruta alternativa a estado.json (para pruebas)")
    ap.add_argument("--permitir-rekordbox-abierto", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args()

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(message)s",
        datefmt="%H:%M:%S",
        handlers=[
            logging.StreamHandler(sys.stdout),
            logging.FileHandler(AQUI / "sync.log", encoding="utf-8"),
        ],
    )
    logging.getLogger("pyrekordbox").setLevel(logging.ERROR)

    if not Path(args.config).exists():
        log.error(f"No existe {args.config}. Copia config.example.json como config.json y ajústalo.")
        return 2
    cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
    log.info(f"===== Sincronización ({args.fase}){' — SIMULACIÓN' if args.simular else ''} =====")

    import pyrekordbox.masterdb.database as rbdb
    from pyrekordbox import MasterDatabase

    if args.permitir_rekordbox_abierto:
        if not args.db:
            raise SystemExit("--permitir-rekordbox-abierto solo vale con --db (una copia)")
        rbdb.get_rekordbox_pid = lambda *a, **k: 0
    elif rbdb.get_rekordbox_pid():
        log.error("Rekordbox está abierto. Ciérralo antes de sincronizar.")
        return 2

    db_path = Path(args.db) if args.db else Path(os.environ["APPDATA"]) / "Pioneer" / "rekordbox" / "master.db"
    if not args.simular:
        copias = db_path.parent / "copias_sync" if args.db else AQUI / "copias_seguridad"
        copia_seguridad(db_path.parent, copias)

    db = MasterDatabase(path=str(db_path))
    estado = Path(args.estado) if args.estado else AQUI / "estado.json"
    s = Sync(cfg, db, args.simular, estado)
    s.guardar_anlz = not args.db  # con una copia de prueba no se tocan los ANLZ reales
    try:
        if args.completar_etiquetas:
            s.completar_etiquetas()
        else:
            s.ejecutar()
        if args.simular:
            db.rollback()
        else:
            if s.cambios:
                db.commit()
            if not args.completar_etiquetas:
                s.ejecutar_pendientes()  # solo tras guardar la base con éxito
                s.guardar_estado()
    except Exception:
        db.rollback()
        log.exception("Error: no se ha guardado ningún cambio en rekordbox")
        return 1
    finally:
        db.close()

    log.info(f"Listo: {s.cambios} cambio(s){' (simulados)' if args.simular else ''}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
