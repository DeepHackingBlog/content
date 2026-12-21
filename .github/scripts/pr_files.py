#!/usr/bin/env python3
"""
Comprueba qué ficheros cambia un Pull Request y prepara las listas para el workflow.

Uso, desde la raíz del repositorio:
    python3 -I .github/scripts/pr_files.py --main origin/main --head <sha de la PR> --out <carpeta>

Los cambios se calculan desde el merge-base: lo que la PR cambia de verdad, no lo que
main ha cambiado después de crear la rama. La PR se rechaza si:
- toca algo fuera de posts/<es|en>/<id>.md, posts/<es|en>/images/<fichero> y
  authors/<es|en>/<id>.md, o borra ficheros;
- trae enlaces simbólicos o submódulos;
- cambia un fichero que también ha cambiado en main desde que se creó la rama:
  aplicarla desharía ese cambio, así que el autor tiene que actualizar su rama.

Escribe en --out, separados por NUL: all.z (todo lo que hay que traer de la PR),
markdown.z (los artículos que procesa process_images.py) y commit.z (lo que se
commitea: artículos y autores; las imágenes nunca van a git).
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

# Los nuevos, en minúsculas; los ya publicados pueden tener mayúsculas (hay dos con
# "Android") y se pueden editar.
POST_MARKDOWN = re.compile(r'^posts/(es|en)/[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*\.md$')
NEW_NAME = re.compile(r'^[^/]+/(es|en)/[a-z0-9]+(?:-[a-z0-9]+)*\.md$|^posts/(es|en)/images/')
# Cualquier nombre de imagen razonable (también con espacios), sin barras, sin
# caracteres de control y sin empezar por punto o dos puntos.
POST_IMAGE = re.compile(r'^posts/(es|en)/images/[^/\x00-\x1f\x7f.:][^/\x00-\x1f\x7f]{0,199}$')
AUTHOR_MARKDOWN = re.compile(r'^authors/(es|en)/[A-Za-z0-9]+(?:-[A-Za-z0-9]+)*\.md$')
REGULAR_FILE_MODES = {"100644", "100755"}


def git(*args: str) -> bytes:
    return subprocess.run(
        ["git", "--literal-pathspecs", *args], check=True, capture_output=True
    ).stdout


def split_nul(data: bytes) -> list[str]:
    return [item.decode("utf-8") for item in data.split(b"\0") if item]


def check_pr(main_ref: str, head: str) -> tuple[dict[str, list[str]], list[str]]:
    errors: list[str] = []
    merge_base = git("merge-base", main_ref, head).decode().strip()

    fields = split_nul(git("diff", "--name-status", "-z", "--no-renames", merge_base, head))
    changes = list(zip(fields[0::2], fields[1::2]))
    if not changes:
        return {}, ["La PR no cambia ningún fichero"]

    paths: list[str] = []
    for status, path in changes:
        if status not in ("A", "M"):
            errors.append(f"{path}: la PR no puede borrar ni cambiar el tipo de un fichero ({status})")
        elif not (POST_MARKDOWN.match(path) or POST_IMAGE.match(path) or AUTHOR_MARKDOWN.match(path)):
            errors.append(
                f"{path}: fuera de lo que puede cambiar una PR de artículo "
                "(posts/<es|en>/<id>.md, posts/<es|en>/images/ y authors/<es|en>/<id>.md)"
            )
        elif status == "A" and not NEW_NAME.match(path):
            errors.append(f"{path}: los ficheros nuevos van en minúsculas, dígitos y guiones")
        else:
            paths.append(path)

    if paths:
        for entry in split_nul(git("ls-tree", "-z", head, "--", *paths)):
            mode, _, rest = entry.partition(" ")
            path = rest.split("\t", 1)[1]
            if mode not in REGULAR_FILE_MODES:
                errors.append(f"{path}: solo se admiten ficheros normales (modo {mode})")

        changed_in_main = set(split_nul(
            git("diff", "--name-only", "-z", merge_base, main_ref, "--", *paths)
        ))
        for path in sorted(changed_in_main):
            errors.append(
                f"{path}: también ha cambiado en main desde que se creó la rama; "
                "el autor tiene que actualizar su rama con main"
            )

    lists = {
        "all": paths,
        "markdown": [p for p in paths if POST_MARKDOWN.match(p)],
        "commit": [p for p in paths if POST_MARKDOWN.match(p) or AUTHOR_MARKDOWN.match(p)],
    }
    return lists, errors


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument("--main", required=True, help="ref de la rama de destino (origin/main)")
    parser.add_argument("--head", required=True, help="commit de la PR que se ha revisado")
    parser.add_argument("--out", required=True, type=Path, help="carpeta donde escribir las listas")
    args = parser.parse_args()

    try:
        lists, errors = check_pr(args.main, args.head)
    except subprocess.CalledProcessError as e:
        print(f"::error::git falló: {e.stderr.decode(errors='replace').strip()}")
        return 1
    except UnicodeDecodeError:
        print("::error::La PR contiene nombres de fichero que no son UTF-8 válido")
        return 1

    if errors:
        for error in errors:
            print(f"::error::{error}")
        return 1

    args.out.mkdir(parents=True, exist_ok=True)
    for name, items in lists.items():
        (args.out / f"{name}.z").write_bytes(b"".join(p.encode() + b"\0" for p in items))
    print("Ficheros de la PR:")
    for path in lists["all"]:
        print(f"  {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
