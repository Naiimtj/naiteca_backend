# Naiteca Backend

Backend de Naiteca: FastAPI, MySQL 8.4 y copias de seguridad. No incluye ni
publica el frontend. Las bibliotecas locales viven en `data/` y las copias se
guardan en `backups/`.

## Entrada HTTPS

Con el frontend Naiteca separado, deja `COMPOSE_PROFILES` vacío. El contenedor
`naiteca-web` conserva 80/443, certificados y Nginx, y encuentra esta API como
`naiteca-api` en `server_proxy`. Solo `db`, `api` y `backup` se inician aquí.

Si no existe el frontend separado, usa `COMPOSE_PROFILES=nginx` para activar el
gateway incluido en este repositorio. Caddy es un fallback con
`COMPOSE_PROFILES=caddy`. No actives ambos gateways junto al frontend separado:
publicarían el mismo dominio y podrían competir por el puerto local 8081.

## Requisitos

Necesitas Docker Compose y un dominio con DNS apuntando al equipo. En modo nginx,
la red `server_proxy` debe existir y `nginx-proxy` debe estar disponible. En modo
Caddy, los puertos 80/443 deben estar libres.

## Puesta en marcha

```bash
cp -n .env.example .env
openssl rand -hex 32
```

Edita `.env`, cambia ambas contraseñas MySQL, pega una clave distinta en
`JWT_SECRET_KEY` y crea el primer administrador con `INITIAL_ADMIN_USERNAME` e
`INITIAL_ADMIN_PASSWORD`.

Con el frontend separado, deja `COMPOSE_PROFILES` vacío. Configura
`NAITECA_PROXY_NETWORK=server_proxy`; el servicio API se anuncia allí como
`naiteca-api` para el Nginx de `naiteca-web`. Si el contenedor API se creó antes
de añadir esta red, recréalo una vez para que Docker registre el alias:

```bash
docker compose up -d --no-deps --force-recreate api
```

Para un backend autónomo sin ese frontend, configura `COMPOSE_PROFILES=nginx`,
`VIRTUAL_HOST`, `LETSENCRYPT_HOST` y `LETSENCRYPT_EMAIL`. Si no existe
nginx-proxy, usa `COMPOSE_PROFILES=caddy` con `NAITECA_DOMAIN` y
`NAITECA_TLS_EMAIL`.

Si el frontend web se sirve desde otro origen, configura su URL exacta en
`CORS_ORIGINS`. Para varios orígenes, usa una lista JSON; no uses `*`:

```text
CORS_ORIGINS=["https://app.naiteca.example"]
```

Después inicia el stack:

```bash
docker compose up -d --build
```

La API queda disponible en `https://tu-dominio/api`. Comprueba el servicio en
`https://tu-dominio/api/health`. El usuario introduce `https://tu-dominio` en
**Servidores de Naiteca** dentro del frontend o de la app móvil.

MySQL no publica ningún puerto en internet. En desarrollo local, MySQL y la API
están disponibles únicamente en `127.0.0.1` mediante `NAITECA_MYSQL_PORT` (3308)
y `NAITECA_API_PORT` (8010). Swagger queda en `http://127.0.0.1:8010/api/docs`.
Con el perfil nginx, el gateway usa `NAITECA_WEB_PORT` (8081) y conserva la ruta
`http://127.0.0.1:8081/api/docs`.

En modo nginx, el único puerto público lo conserva el stack compartido; en modo
Caddy, Caddy publica 80/443. Las sesiones web del frontend configurado en
`CORS_ORIGINS` requieren HTTPS.

Solo el fallback Caddy prioriza el intercambio TLS 1.3 híbrido
`X25519MLKEM768`, con X25519 y `secp256r1` como alternativas. El modo nginx
mantiene la configuración TLS y los certificados del proxy compartido, incluida
su renovación actual. Esto no convierte los certificados ni los datos almacenados
en poscuánticos.

Los contenedores mantienen `restart: "no"`: tras reiniciar el equipo vuelve a
ejecutarse `docker compose up -d`. Conserva `.env`, `data/`, `backups/` y el
volumen `mysql_data`; no uses `docker compose down -v` para actualizar.

## Copias de seguridad

Las copias son archivos `.sql.gz` y contienen exclusivamente toda la información
almacenada en MySQL: usuarios, seguidores y solicitudes, estanterías y sus elementos,
favoritos, progreso y marcadores, preferencias de lectura, Kobo, metadatos, autores,
etiquetas, colecciones, bibliotecas y las imágenes subidas guardadas como BLOB.

Los archivos físicos de libros/comics, portadas laterales y papelera de `data/` no
se leen ni se copian. Tampoco se copia `/cache`, porque sus vistas y rendiciones se
regeneran desde los libros y desde MySQL. Esta tarea no pretende respaldar el NAS.

Cada dump se crea con transacción consistente, `--quick` y `--hex-blob`. Antes de
publicarse se comprueba que está completo, que incluye la revisión Alembic y que
la lista de tablas coincide exactamente con `information_schema`. Si una copia
queda vacía, truncada o le falta una tabla, no se publica ni sustituye una anterior.

Una restauración prepara y valida una copia SQL previa; si algo falla, repone la base.
El arranque completa ese rollback si se produjo un corte. Las sesiones se invalidan.
La caché derivada se conserva; solo se invalidan rendiciones de portadas subidas que
proceden de BLOB de MySQL. Si falta un póster de biblioteca o colección, el siguiente
escaneo incremental lo genera una sola vez. Las portadas de libros solo se vuelven a
generar durante un escaneo profundo explícito. Los endpoints de imágenes no decodifican
libros ni rutas del catálogo, y los archivos físicos de las bibliotecas no cambian.

Guarda `.env` y `JWT_SECRET_KEY` de forma separada para la configuración y las
credenciales cifradas del NAS. Los dumps antiguos que no superan la validación de
Naiteca no se pueden restaurar.

## Diagnóstico de pósteres

Al terminar cada biblioteca, el escaneo normal (manual o programado) comprueba los
pósteres de sus colecciones, tanto en Libros como en Cómics. Si falta una de las
versiones `thumb` o `full`, o está vacía, la recupera de la imagen subida en MySQL
o del póster encontrado en la carpeta local o del NAS. Funciona aunque ese origen
solo contenga el póster y los libros estén en otro. No vuelve a generar los pares
completos ni abre libros para esta reparación. Si un original no se puede recuperar,
el escaneo informa del problema y conserva la referencia y el tamaño que siga disponible.

Si `/api/collections/72` responde 200 pero `/api/collections/72/poster` devuelve
404 y necesitas repararlo sin esperar al próximo escaneo, comprueba los dos tamaños
en la caché del **servidor que recibió la petición**.
Dentro del contenedor API, por ejemplo:

```bash
python -m app.cli repair-posters --check 22 34 72
python -m app.cli repair-posters 22 34 72
```

`--check` no contacta con el NAS ni escribe; devuelve código 1 si alguna colección
no está lista. Sin esa opción, el comando omite los pósteres ya completos y recupera
los restantes desde la imagen subida en MySQL o la carpeta de la colección (local o
NAS). Si no encuentra una imagen válida, lo indica sin borrar la referencia. No
escanea libros ni genera páginas del lector. Para diagnosticar una página de lectura
hace falta el estado de `/api/books/{id}/read/pages/1`, no el del póster.

## Lectura de cómics del NAS

Al abrir `/api/books/{id}/read` para un cómic del NAS, la API intenta preparar en
segundo plano el siguiente capítulo de la misma colección e idioma si también está
en el NAS. Por eso pueden aparecer lecturas SMB de ese archivo antes de cambiar de
capítulo. Se preparan hasta seis páginas iniciales y, durante la lectura, hasta
tres por delante de la solicitada. La precarga no modifica el progreso de lectura.

`NAS_CACHE_MAX_MB` controla la caché de originales y `PREVIEW_CACHE_MAX_MB` la de
páginas. Si ya están todas las páginas, la precarga no descarga el original. Una
apertura directa sin caché o un cambio de capítulo antes de terminar la transferencia
todavía puede tener que esperar al NAS.
