#!/usr/bin/env python3
"""
Procesa las imágenes de los artículos de un Pull Request: las valida, las optimiza
con ImageMagick, las sube al CDN y reescribe las referencias del Markdown.

Uso, desde la raíz del repositorio:
    python3 -I .github/scripts/process_images.py posts/es/<id>.md [posts/en/<id>.md ...]

Variables de entorno: DRY_RUN ("true": solo valida), CDN_UPLOAD_TOKEN, CDN_BASE_URL.

Las imágenes y el Markdown vienen de Pull Requests de terceros. Por eso:
- solo se leen imágenes que están dentro de la carpeta images/ del artículo: nunca se
  sigue una ruta relativa que salga de ella ni un enlace simbólico;
- el formato se detecta por su firma y se le indica a ImageMagick (png:, jpeg:...) para
  que no interprete el fichero como otro formato, con límites de memoria, disco y tiempo;
- el id del artículo forma parte de la ruta en el CDN, así que solo admite minúsculas,
  dígitos y guiones;
- ante cualquier error termina con código 1 sin reescribir ningún Markdown ni borrar
  imágenes, y el workflow no commitea nada.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote

import requests
import yaml

CDN_BASE_URL = os.environ.get("CDN_BASE_URL", "https://cdn.deephacking.tech")
CDN_UPLOAD_TOKEN = os.environ.get("CDN_UPLOAD_TOKEN", "")
DRY_RUN = os.environ.get("DRY_RUN", "false").lower() == "true"
IMAGES_FOLDER_NAME = "images"
MAX_IMAGE_ID_SEARCH = 500
# Ids seguidos sin imagen en el CDN tras los que se deja de buscar ids ocupados.
MAX_CONSECUTIVE_MISSING = 10

ARTICLE_ID_PATTERN = re.compile(r'^[a-z0-9]+(?:-[a-z0-9]+)*$')

# Coder de ImageMagick para cada formato detectado por su firma.
MAGICK_CODERS = {
    "png": "png",
    "jpeg": "jpeg",
    "gif": "gif",
    "webp": "webp",
    "avif": "avif",
    "bmp": "bmp",
}

MAGICK_LIMITS = [
    "-limit", "memory", "256MiB",
    "-limit", "map", "512MiB",
    "-limit", "disk", "1GiB",
    "-limit", "time", "120",
]

EXTENSION_TO_MIME = {
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".png": "image/png",
    ".webp": "image/webp",
    ".avif": "image/avif",
    ".gif": "image/gif",
}

FRONTMATTER_PATTERN = re.compile(r'^---\s*\n(.*?)\n---\s*\n', re.DOTALL)
IMAGE_PATTERN = re.compile(r'!\[([^\]]*)\]\(([^)\s]+)(?:\s+["\'][^"\']*["\'])?\)')
# Lo mismo que considera remoto la vista previa (blog/preview/lib/images.ts): un
# esquema (https:, data:...), una URL sin protocolo (//), una ruta absoluta o un ancla.
REMOTE_REF_PATTERN = re.compile(r'^(?:[a-z][a-z0-9+.-]*:|//|/|#)', re.IGNORECASE)
# Apertura de un bloque de código delimitado (``` o ~~~, hasta 3 espacios de sangría).
FENCE_OPEN_PATTERN = re.compile(r'^ {0,3}(`{3,}|~{3,})')
INLINE_CODE_PATTERN = re.compile(r'(?<!`)(`+)(?!`)(.+?)(?<!`)\1(?!`)')
# Red de seguridad: referencias a images/ que IMAGE_PATTERN no reconoce (HTML, <...>).
LEFTOVER_LOCAL_REF_PATTERN = re.compile(
    r'(?:\]\(\s*<?\s*|src\s*=\s*["\']?)(?:\./)?images/', re.IGNORECASE
)


class ProcessingError(Exception):
    """Error que impide publicar el artículo tal como está."""


@dataclass
class ProcessingResult:
    slug: str
    images_processed: int = 0
    images_uploaded: int = 0
    errors: list[str] = field(default_factory=list)


@dataclass
class ArticleGroup:
    article_id: str
    md_files: list[Path] = field(default_factory=list)
    images_dirs: list[Path] = field(default_factory=list)


@dataclass
class ImageUse:
    md_path: Path
    ref: str
    kind: str  # "cover" (campo image: del front matter) o "body"


@dataclass
class ImageToProcess:
    resolved_path: Path
    image_format: str
    assigned_id: int
    is_cover: bool
    cdn_url: str = ""


def code_ranges(text: str) -> list[tuple[int, int]]:
    """Rangos (inicio, fin) del código del Markdown: bloques delimitados, según CommonMark
    (cierran con el mismo carácter y al menos la misma longitud; sin cierre, llegan al
    final), y código en línea fuera de ellos. Lo que hay dentro no son imágenes del
    artículo: la guía de envío enseña ![Primera imagen](./images/imagen-1.png) en un
    bloque ```markdown."""
    ranges: list[tuple[int, int]] = []
    prose: list[tuple[int, int]] = []
    pos = 0
    fence: str | None = None
    fence_start = 0
    prose_start = 0
    for line in text.splitlines(keepends=True):
        stripped = line.rstrip("\r\n")
        if fence is None:
            m = FENCE_OPEN_PATTERN.match(stripped)
            if m and not (m.group(1)[0] == "`" and "`" in stripped[m.end():]):
                fence, fence_start = m.group(1), pos
                prose.append((prose_start, pos))
        else:
            closing = stripped.lstrip(" ")
            if (len(stripped) - len(closing) <= 3 and closing.rstrip(" \t")
                    and set(closing.rstrip(" \t")) == {fence[0]}
                    and len(closing.rstrip(" \t")) >= len(fence)):
                ranges.append((fence_start, pos + len(line)))
                fence, prose_start = None, pos + len(line)
        pos += len(line)
    if fence is not None:
        ranges.append((fence_start, len(text)))
    else:
        prose.append((prose_start, len(text)))
    for p_start, p_end in prose:
        for m in INLINE_CODE_PATTERN.finditer(text, p_start, p_end):
            ranges.append((m.start(), m.end()))
    return sorted(ranges)


def in_code(position: int, ranges: list[tuple[int, int]]) -> bool:
    return any(start <= position < end for start, end in ranges)


def is_remote_ref(ref: str) -> bool:
    return bool(REMOTE_REF_PATTERN.match(ref))


def detect_image_format(file_path: Path) -> str:
    if file_path.is_symlink():
        raise ProcessingError(f"{file_path}: symbolic links are not allowed")
    if not file_path.is_file():
        raise ProcessingError(f"{file_path}: not a file")
    try:
        with open(file_path, 'rb') as f:
            header = f.read(64)
    except OSError as e:
        raise ProcessingError(f"{file_path}: cannot read file: {e}") from e

    if header.startswith(b'\x89PNG\r\n\x1a\n'):
        return "png"
    if header.startswith(b'\xff\xd8\xff'):
        return "jpeg"
    if header.startswith((b'GIF87a', b'GIF89a')):
        return "gif"
    if header.startswith(b'RIFF') and header[8:12] == b'WEBP':
        return "webp"
    if header[4:8] == b'ftyp':
        box_size = min(int.from_bytes(header[0:4], "big"), len(header))
        brands = [header[8:12]] + [header[i:i + 4] for i in range(16, box_size - 3, 4)]
        if b'avif' in brands or b'avis' in brands:
            return "avif"
    if header.startswith(b'BM'):
        return "bmp"
    raise ProcessingError(
        f"{file_path}: unsupported or invalid image format "
        "(allowed: PNG, JPEG, GIF, WebP, AVIF, BMP)"
    )


def parse_frontmatter(content: str) -> tuple[dict, str, int]:
    match = FRONTMATTER_PATTERN.match(content)
    if not match:
        return {}, content, 0
    try:
        frontmatter = yaml.safe_load(match.group(1)) or {}
    except yaml.YAMLError as e:
        raise ProcessingError(f"invalid YAML front matter: {e}") from e
    if not isinstance(frontmatter, dict):
        raise ProcessingError("front matter is not a YAML mapping")
    return frontmatter, content[match.end():], match.end()


def get_article_id(frontmatter: dict, md_path: Path) -> str:
    article_id = frontmatter.get('id')
    if article_id is None or article_id == "":
        article_id = md_path.stem
    if not isinstance(article_id, str):
        raise ProcessingError("'id' must be a string")
    article_id = article_id.strip()
    if not ARTICLE_ID_PATTERN.match(article_id):
        raise ProcessingError(
            f"id '{article_id}' must use only lowercase letters, digits and hyphens"
        )
    return article_id


def check_cdn_image_exists(slug: str, image_id: int, extension: str = "avif") -> bool:
    # Solo un 404 significa que no existe: un error de red o un 5xx no puede tomarse
    # como "libre", porque se sobrescribiría una imagen publicada.
    url = f"{CDN_BASE_URL}/i/posts/{slug}/{slug}-{image_id}.{extension}"
    try:
        response = requests.head(url, timeout=10)
    except requests.RequestException as e:
        raise ProcessingError(f"cannot check {url}: {e}") from e
    if response.status_code == 200:
        return True
    if response.status_code == 404:
        return False
    raise ProcessingError(f"unexpected HTTP {response.status_code} checking {url}")


def get_existing_image_ids(slug: str) -> set[int]:
    existing: set[int] = set()
    if check_cdn_image_exists(slug, 0, "webp"):
        existing.add(0)
    missing_in_a_row = 0
    for i in range(1, MAX_IMAGE_ID_SEARCH):
        if check_cdn_image_exists(slug, i, "avif"):
            existing.add(i)
            missing_in_a_row = 0
        else:
            missing_in_a_row += 1
            if missing_in_a_row > MAX_CONSECUTIVE_MISSING:
                break
    return existing


def run_magick(args: list[str]) -> None:
    # Entorno mínimo: ImageMagick procesa imágenes de terceros y no debe ver el token del CDN.
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8"}
    subprocess.run(["convert", *MAGICK_LIMITS, *args], check=True, capture_output=True, env=env)


def optimize_cover(src: Path, image_format: str, dst: Path) -> None:
    run_magick([
        f"{MAGICK_CODERS[image_format]}:{src}",
        "-resize", "1200x630^",
        "-gravity", "center",
        "-extent", "1200x630",
        "-quality", "90",
        "-strip",
        f"webp:{dst}",
    ])


def optimize_content(src: Path, image_format: str, dst: Path) -> None:
    run_magick([
        f"{MAGICK_CODERS[image_format]}:{src}",
        "-quality", "60",
        "-strip",
        f"avif:{dst}",
    ])


def upload_to_cdn(file_path: Path, cdn_key: str) -> bool:
    if DRY_RUN:
        print(f"  [DRY-RUN] Would upload: {cdn_key}")
        return True

    url = f"{CDN_BASE_URL}/i/{cdn_key}"
    mime_type = EXTENSION_TO_MIME.get(file_path.suffix.lower(), "application/octet-stream")
    headers = {
        "Authorization": f"Bearer {CDN_UPLOAD_TOKEN}",
        "Content-Type": mime_type,
    }
    try:
        with open(file_path, 'rb') as f:
            response = requests.put(url, data=f, headers=headers, timeout=60)
    except (requests.RequestException, OSError) as e:
        print(f"  [✗] Upload error: {e}")
        return False
    if response.status_code == 201:
        print(f"  [✓] Uploaded: {cdn_key}")
        return True
    print(f"  [✗] Upload failed ({response.status_code}): {cdn_key}")
    return False


def group_articles_by_id(md_files: list[Path]) -> tuple[dict[str, ArticleGroup], list[str]]:
    groups: dict[str, ArticleGroup] = {}
    errors: list[str] = []

    for md_path in md_files:
        try:
            if md_path.is_symlink() or not md_path.is_file():
                raise ProcessingError("not a regular file")
            frontmatter, _, _ = parse_frontmatter(md_path.read_text(encoding='utf-8'))
            article_id = get_article_id(frontmatter, md_path)
        except ProcessingError as e:
            errors.append(f"{md_path}: {e}")
            continue

        group = groups.setdefault(article_id, ArticleGroup(article_id=article_id))
        group.md_files.append(md_path)

        images_dir = md_path.parent / IMAGES_FOLDER_NAME
        if images_dir.is_symlink():
            errors.append(f"{images_dir}: symbolic links are not allowed")
        elif images_dir.is_dir() and images_dir not in group.images_dirs:
            group.images_dirs.append(images_dir)

    return groups, errors


def find_local_image(ref: str, images_dirs: list[Path]) -> Path | None:
    """Busca la imagen por su nombre en las carpetas images/ del artículo.

    Se busca por nombre (así la versión en inglés encuentra las imágenes de
    posts/es/images) y nunca se sigue la ruta tal cual: ../ o un enlace simbólico
    podrían leer cualquier fichero del runner. Devuelve None si no existe.
    """
    name = Path(unquote(ref)).name
    if name in ("", ".", ".."):
        raise ProcessingError(f"'{ref}': invalid image reference")
    for images_dir in images_dirs:
        candidate = images_dir / name
        if candidate.is_symlink():
            raise ProcessingError(f"'{ref}': symbolic links are not allowed")
        if candidate.is_file():
            if not candidate.resolve().is_relative_to(images_dir.resolve()):
                raise ProcessingError(f"'{ref}': resolves outside the images folder")
            return candidate
    return None


def collect_image_uses(group: ArticleGroup):
    """Devuelve (usos por imagen, formato por imagen, portada local, Markdown cuya
    portada local no está en images/ y debe existir ya en el CDN, errores)."""
    uses: dict[Path, list[ImageUse]] = {}
    formats: dict[Path, str] = {}
    cover_path: Path | None = None
    cover_from_cdn: list[Path] = []
    errors: list[str] = []
    folders = ", ".join(str(d) for d in group.images_dirs) or "(no images/ folder)"

    def add_use(path: Path, use: ImageUse) -> None:
        if path not in formats:
            formats[path] = detect_image_format(path)
        uses.setdefault(path, []).append(use)

    for md_path in group.md_files:
        frontmatter, body, _ = parse_frontmatter(md_path.read_text(encoding='utf-8'))

        cover_ref = frontmatter.get('image')
        if cover_ref is not None and not isinstance(cover_ref, str):
            errors.append(f"{md_path}: 'image' must be a string")
        elif cover_ref and cover_ref.strip() and not is_remote_ref(cover_ref.strip()):
            cover_ref = cover_ref.strip()
            try:
                path = find_local_image(cover_ref, group.images_dirs)
                if path is None:
                    # Vale si la portada ya está en el CDN (por ejemplo, la versión en
                    # inglés de un artículo ya publicado); se comprueba después.
                    cover_from_cdn.append(md_path)
                else:
                    if cover_path is not None and path != cover_path:
                        raise ProcessingError(
                            f"cover '{cover_ref}' differs from the other language version's cover"
                        )
                    cover_path = path
                    add_use(path, ImageUse(md_path, cover_ref, "cover"))
            except ProcessingError as e:
                errors.append(f"{md_path}: {e}")

        code = code_ranges(body)
        for match in IMAGE_PATTERN.finditer(body):
            ref = match.group(2)
            # Una imagen cuyo inicio está dentro de código es un ejemplo, no una imagen
            # (pero `código` dentro del texto alternativo no la convierte en código).
            if is_remote_ref(ref) or in_code(match.start(), code):
                continue
            try:
                path = find_local_image(ref, group.images_dirs)
                if path is None:
                    raise ProcessingError(f"'{ref}': image not found in {folders}")
                add_use(path, ImageUse(md_path, ref, "body"))
            except ProcessingError as e:
                errors.append(f"{md_path}: {e}")

    return uses, formats, cover_path, cover_from_cdn, errors


def set_frontmatter_image(content: str, url: str) -> str:
    """Cambia el campo image: solo dentro del front matter."""
    match = FRONTMATTER_PATTERN.match(content)
    if not match:
        raise ProcessingError("no front matter")
    new_fm, count = re.subn(
        r'^image:.*$', f'image: "{url}"', match.group(1), count=1, flags=re.MULTILINE
    )
    if count == 0:
        raise ProcessingError("front matter has no image field")
    return content[:match.start(1)] + new_fm + content[match.end(1):]


def rewrite_markdown(
    content: str,
    md_path: Path,
    ref_paths: dict[tuple[Path, str], Path],
    body_urls: dict[Path, str],
    cover_url: str | None,
) -> str:
    frontmatter, body, body_start = parse_frontmatter(content)

    code = code_ranges(body)

    def replace(match: re.Match) -> str:
        ref = match.group(2)
        if is_remote_ref(ref) or in_code(match.start(), code):
            return match.group(0)
        return f"![{match.group(1)}]({body_urls[ref_paths[(md_path, ref)]]})"

    new_body = IMAGE_PATTERN.sub(replace, body)
    new_code = code_ranges(new_body)
    for leftover in LEFTOVER_LOCAL_REF_PATTERN.finditer(new_body):
        if not in_code(leftover.start(), new_code):
            line = new_body[:leftover.start()].count("\n") + 1
            raise ProcessingError(
                f"unsupported local image reference near body line {line}: use ![alt](./images/<file>)"
            )
    new_content = content[:body_start] + new_body
    if cover_url:
        new_content = set_frontmatter_image(new_content, cover_url)
    return new_content


def print_summary(result: ProcessingResult, unique_images: int) -> None:
    print(f"\n{'─'*60}")
    print(f"Summary for {result.slug}:")
    print(f"  Unique images: {unique_images}")
    print(f"  Images processed: {result.images_processed}")
    print(f"  Images uploaded: {result.images_uploaded}")
    if result.errors:
        print(f"  Errors: {len(result.errors)}")
        for err in result.errors:
            print(f"    - {err}")
    print(f"{'─'*60}")


def process_article_group(group: ArticleGroup) -> tuple[ProcessingResult, dict[Path, str]]:
    """Procesa un artículo (todas sus versiones de idioma). Devuelve el resultado y el
    Markdown reescrito de cada fichero; no escribe nada en disco."""
    result = ProcessingResult(slug=group.article_id)
    article_id = group.article_id

    mode_label = "[DRY-RUN MODE]" if DRY_RUN else "[PRODUCTION MODE]"
    print(f"\n{'='*60}")
    print(f"{mode_label} Processing article group: {article_id}")
    print(f"Files in group: {[str(f) for f in group.md_files]}")
    print(f"Images folders: {[str(d) for d in group.images_dirs] or 'none'}")
    print(f"{'='*60}")

    uses, formats, cover_path, cover_from_cdn, errors = collect_image_uses(group)
    result.errors.extend(errors)
    if result.errors:
        print_summary(result, len(uses))
        return result, {}

    if not uses and not cover_from_cdn:
        print("No local images to process")
        print_summary(result, 0)
        return result, {}

    content_paths = [p for p, us in uses.items() if any(u.kind == "body" for u in us)]
    try:
        if cover_from_cdn and not check_cdn_image_exists(article_id, 0, "webp"):
            raise ProcessingError(
                "local cover not found in images/ and the article has no cover on the CDN yet"
            )
        print("\nChecking existing images in CDN...")
        existing_ids = get_existing_image_ids(article_id) if content_paths else set()
    except ProcessingError as e:
        result.errors.append(str(e))
        print_summary(result, len(uses))
        return result, {}
    print(f"Existing IDs in CDN: {sorted(existing_ids) if existing_ids else 'none'}")

    # Si la portada también aparece en el cuerpo, se procesa dos veces: como portada
    # (webp recortada) y como imagen de contenido (avif sin recortar).
    images: list[ImageToProcess] = []
    if cover_path:
        images.append(ImageToProcess(cover_path, formats[cover_path], 0, True))
    next_id = max(existing_ids, default=0) + 1
    for path in content_paths:
        images.append(ImageToProcess(path, formats[path], next_id, False))
        next_id += 1

    print("\nID assignments:")
    for img in images:
        print(f"  {img.resolved_path.name} → ID {img.assigned_id} ({'cover' if img.is_cover else 'content'})")

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)
        for n, img in enumerate(images):
            ext = "webp" if img.is_cover else "avif"
            # Copia con un nombre fijo: ImageMagick interpreta ":" y "[...]" en los nombres.
            source_copy = tmp_path / f"source-{n}"
            shutil.copyfile(img.resolved_path, source_copy)
            optimized = tmp_path / f"{article_id}-{img.assigned_id}.{ext}"
            print(f"\nOptimizing: {img.resolved_path.name} → {optimized.name}")
            try:
                if img.is_cover:
                    optimize_cover(source_copy, img.image_format, optimized)
                else:
                    optimize_content(source_copy, img.image_format, optimized)
            except subprocess.CalledProcessError as e:
                detail = (e.stderr or b"").decode(errors="replace").strip()[:500]
                result.errors.append(f"failed to optimize {img.resolved_path.name}: {detail or e}")
                continue
            if not optimized.is_file():
                result.errors.append(
                    f"failed to optimize {img.resolved_path.name}: the conversion did not produce a "
                    "single image (animated GIF?)"
                )
                continue
            # Sin codificador AVIF, ImageMagick avisa, sale con 0 y escribe la imagen en su
            # formato original: así se publicaron PNG y JPEG con extensión .avif.
            try:
                produced = detect_image_format(optimized)
            except ProcessingError:
                produced = "unknown"
            if produced != ext:
                result.errors.append(
                    f"failed to optimize {img.resolved_path.name}: ImageMagick wrote {produced}, not "
                    f"{ext} (is libheif-plugin-aomenc installed?)"
                )
                continue

            cdn_key = f"posts/{article_id}/{article_id}-{img.assigned_id}.{ext}"
            if upload_to_cdn(optimized, cdn_key):
                img.cdn_url = f"{CDN_BASE_URL}/i/{cdn_key}"
                if not DRY_RUN:
                    result.images_uploaded += 1
            else:
                result.errors.append(f"failed to upload {cdn_key}")
            result.images_processed += 1

    if result.errors:
        print_summary(result, len(images))
        return result, {}

    ref_paths = {(u.md_path, u.ref): path for path, us in uses.items() for u in us}
    body_urls = {img.resolved_path: img.cdn_url for img in images if not img.is_cover}
    cover_cdn_url = next(
        (img.cdn_url for img in images if img.is_cover),
        f"{CDN_BASE_URL}/i/posts/{article_id}/{article_id}-0.webp",
    )
    covered_mds = {u.md_path for us in uses.values() for u in us if u.kind == "cover"}
    covered_mds.update(cover_from_cdn)

    new_contents: dict[Path, str] = {}
    for md_path in group.md_files:
        content = md_path.read_text(encoding='utf-8')
        try:
            new_contents[md_path] = rewrite_markdown(
                content, md_path, ref_paths, body_urls,
                cover_cdn_url if md_path in covered_mds else None,
            )
        except ProcessingError as e:
            result.errors.append(f"{md_path}: {e}")

    print_summary(result, len(images))
    return result, ({} if result.errors else new_contents)


def main() -> int:
    if len(sys.argv) < 2:
        print("Usage: python3 -I process_images.py <file1.md> [file2.md ...]")
        return 1

    mode_label = "DRY-RUN (validation only)" if DRY_RUN else "PRODUCTION (will upload to CDN)"
    print(f"\n{'='*60}")
    print(f"MODE: {mode_label}")
    print(f"{'='*60}")

    if not DRY_RUN and not CDN_UPLOAD_TOKEN:
        print("Error: CDN_UPLOAD_TOKEN environment variable not set")
        return 1

    if shutil.which("convert") is None:
        print("Error: ImageMagick (convert) not found in PATH")
        return 1

    md_files = [Path(f) for f in sys.argv[1:] if f.endswith('.md')]
    if not md_files:
        print("No markdown files to process")
        return 0
    print(f"Files to process: {len(md_files)}")

    groups, errors = group_articles_by_id(md_files)
    print(f"Article groups (by frontmatter.id): {len(groups)}")

    results: list[ProcessingResult] = []
    rewritten: dict[Path, str] = {}
    if not errors:
        for group in groups.values():
            result, new_contents = process_article_group(group)
            results.append(result)
            rewritten.update(new_contents)
            errors.extend(f"[{result.slug}] {err}" for err in result.errors)

    print(f"\n{'='*60}")
    print("FINAL SUMMARY")
    print(f"{'='*60}")
    print(f"Article groups processed: {len(results)}")
    print(f"Total images processed: {sum(r.images_processed for r in results)}")
    print(f"Total images uploaded: {sum(r.images_uploaded for r in results)}")
    print(f"Total errors: {len(errors)}")

    if errors:
        print("\nErrors encountered (no Markdown file was modified):")
        for err in errors:
            print(f"  {err}")
        return 1

    # Solo con todo correcto se escribe el Markdown y se borran las carpetas de
    # imágenes (pueden compartirlas varios artículos de la misma PR).
    if DRY_RUN:
        for md_path in rewritten:
            print(f"  [DRY-RUN] Would update: {md_path}")
    else:
        for md_path, new_content in rewritten.items():
            md_path.write_text(new_content, encoding='utf-8')
            print(f"  [✓] Updated: {md_path}")
        for images_dir in {d for g in groups.values() for d in g.images_dirs}:
            if images_dir.exists():
                shutil.rmtree(images_dir)
                print(f"  [✓] Images folder removed: {images_dir}")

    print("\n[✓] All articles processed successfully")
    return 0


if __name__ == "__main__":
    sys.exit(main())
