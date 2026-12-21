"""Tests de process_images.py.

Ejecutar desde .github/scripts:  python3 -m unittest -v test_process_images
Usan un CDN falso local y simulan ImageMagick, salvo RealImageMagickTest, que solo se
ejecuta si `convert` está instalado (en el runner de GitHub lo está).
"""

from __future__ import annotations

import contextlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import process_images as pi  # noqa: E402

REAL_RUN_MAGICK = pi.run_magick

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
ID = "articulo-de-prueba"


class FakeCDN:
    """CDN falso: HEAD responde 200 si la clave existe, 404 si no; PUT responde 201."""

    def __init__(self):
        self.existing: set[str] = set()
        self.head_status: dict[str, int] = {}
        self.put_status: dict[str, int] = {}
        self.uploaded: list[str] = []
        cdn = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_HEAD(self):
                key = self.path.removeprefix("/i/")
                status = cdn.head_status.get(key, 200 if key in cdn.existing else 404)
                self.send_response(status)
                self.end_headers()

            def do_PUT(self):
                key = self.path.removeprefix("/i/")
                self.rfile.read(int(self.headers.get("Content-Length", 0)))
                status = cdn.put_status.get(key, 201)
                if status == 201:
                    cdn.uploaded.append(key)
                    cdn.existing.add(key)
                self.send_response(status)
                self.end_headers()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


AVIF = b"\x00\x00\x00\x1cftypavif" + b"\x00" * 32
WEBP = b"RIFF\x00\x00\x00\x00WEBPVP8 " + b"\x00" * 32


def fake_magick(args):
    """Simula ImageMagick: escribe en la salida (último argumento) la firma del formato pedido."""
    coder, out = args[-1].split(":", 1)
    Path(out).write_bytes(AVIF if coder == "avif" else WEBP)


def article(article_id=ID, image='"./images/portada.png"', body="", lang="es"):
    return (
        "---\n"
        f'id: {article_id}\n'
        'title: "Título"\n'
        f"image: {image}\n"
        f'lang: "{lang}"\n'
        "---\n\n"
        f"{body}\n"
    )


class ProcessImagesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.es = self.tmp / "posts" / "es"
        self.en = self.tmp / "posts" / "en"
        self.images = self.es / "images"
        self.images.mkdir(parents=True)
        self.en.mkdir(parents=True)
        self.cdn = FakeCDN()
        patches = [
            mock.patch.object(pi, "CDN_BASE_URL", self.cdn.url),
            mock.patch.object(pi, "CDN_UPLOAD_TOKEN", "token"),
            mock.patch.object(pi, "DRY_RUN", False),
            mock.patch.object(pi, "run_magick", fake_magick),
            mock.patch.object(pi.shutil, "which", return_value="/usr/bin/convert"),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.cdn.close)
        self.addCleanup(shutil.rmtree, self.tmp)

    def image(self, name, data=PNG):
        path = self.images / name
        path.write_bytes(data)
        return path

    def write(self, path, text):
        path.write_text(text, encoding="utf-8")
        return path

    def run_main(self, *md_paths):
        out = io.StringIO()
        with mock.patch.object(sys, "argv", ["process_images.py", *map(str, md_paths)]):
            with contextlib.redirect_stdout(out):
                code = pi.main()
        return code, out.getvalue()

    def url(self, n, ext="avif", article_id=ID):
        return f"{self.cdn.url}/i/posts/{article_id}/{article_id}-{n}.{ext}"

    # Camino feliz

    def test_happy_path_es_and_en(self):
        self.image("portada.png")
        self.image("a.png")
        self.image("b c.png")
        self.image("diagrama-en.png")
        es = self.write(self.es / f"{ID}.md", article(
            body="![A](./images/a.png)\n\n![B](images/b%20c.png)"))
        en = self.write(self.en / "test-article.md", article(
            lang="en", body="![A](./images/a.png)\n\n![D](./images/diagrama-en.png)"))

        code, out = self.run_main(es, en)

        self.assertEqual(code, 0, out)
        es_text, en_text = es.read_text(), en.read_text()
        self.assertIn(f'image: "{self.url(0, "webp")}"', es_text)
        self.assertIn(f'image: "{self.url(0, "webp")}"', en_text)
        self.assertIn(f"![A]({self.url(1)})", es_text)
        self.assertIn(f"![B]({self.url(2)})", es_text)
        self.assertIn(f"![A]({self.url(1)})", en_text)
        self.assertIn(f"![D]({self.url(3)})", en_text)
        self.assertFalse(self.images.exists())
        self.assertEqual(len(self.cdn.uploaded), 4)

    def test_numbering_continues_after_existing_ids(self):
        self.cdn.existing.update({f"posts/{ID}/{ID}-1.avif", f"posts/{ID}/{ID}-2.avif"})
        self.image("a.png")
        es = self.write(self.es / f"{ID}.md", article(image='""', body="![A](./images/a.png)"))
        code, out = self.run_main(es)
        self.assertEqual(code, 0, out)
        self.assertIn(f"![A]({self.url(3)})", es.read_text())

    # Fallos que no deben publicar nada

    def assert_failed_untouched(self, code, out, md, original):
        self.assertEqual(code, 1, out)
        self.assertEqual(md.read_text(), original)
        self.assertTrue(self.images.exists())

    def test_upload_failure_fails_and_leaves_markdown(self):
        self.image("a.png")
        original = article(image='""', body="![A](./images/a.png)")
        es = self.write(self.es / f"{ID}.md", original)
        self.cdn.put_status[f"posts/{ID}/{ID}-1.avif"] = 500
        code, out = self.run_main(es)
        self.assert_failed_untouched(code, out, es, original)

    def test_cdn_check_error_is_fatal(self):
        self.image("a.png")
        original = article(image='""', body="![A](./images/a.png)")
        es = self.write(self.es / f"{ID}.md", original)
        self.cdn.head_status[f"posts/{ID}/{ID}-1.avif"] = 500
        code, out = self.run_main(es)
        self.assert_failed_untouched(code, out, es, original)
        self.assertEqual(self.cdn.uploaded, [])

    def test_missing_image_is_an_error(self):
        self.image("a.png")
        original = article(image='""', body="![A](./images/a.png)\n![X](./images/no-existe.png)")
        es = self.write(self.es / f"{ID}.md", original)
        code, out = self.run_main(es)
        self.assert_failed_untouched(code, out, es, original)
        self.assertIn("no-existe.png", out)

    def test_path_traversal_is_rejected(self):
        self.image("a.png")
        (self.tmp / "posts" / "secreto.png").write_bytes(PNG)
        original = article(image='""', body="![S](../secreto.png)")
        es = self.write(self.es / f"{ID}.md", original)
        code, out = self.run_main(es)
        self.assert_failed_untouched(code, out, es, original)
        self.assertEqual(self.cdn.uploaded, [])

    def test_symlink_is_rejected(self):
        outside = self.tmp / "fuera.png"
        outside.write_bytes(PNG)
        (self.images / "enlace.png").symlink_to(outside)
        original = article(image='""', body="![L](./images/enlace.png)")
        es = self.write(self.es / f"{ID}.md", original)
        code, out = self.run_main(es)
        self.assert_failed_untouched(code, out, es, original)

    def test_svg_is_rejected(self):
        self.image("dibujo.svg", b"<svg xmlns='http://www.w3.org/2000/svg'></svg>")
        original = article(image='""', body="![S](./images/dibujo.svg)")
        es = self.write(self.es / f"{ID}.md", original)
        code, out = self.run_main(es)
        self.assert_failed_untouched(code, out, es, original)
        self.assertIn("unsupported", out)

    def test_fake_avif_is_rejected(self):
        self.image("falso.avif", b"\x00\x00\x00" + b"%!PS-Adobe" + b"\x00" * 32)
        original = article(image='""', body="![F](./images/falso.avif)")
        es = self.write(self.es / f"{ID}.md", original)
        code, out = self.run_main(es)
        self.assert_failed_untouched(code, out, es, original)

    def test_html_image_with_local_path_is_rejected(self):
        self.image("a.png")
        self.image("b.png")
        original = article(image='""', body='<img src="./images/a.png" alt="A">\n\n![B](./images/b.png)')
        es = self.write(self.es / f"{ID}.md", original)
        code, out = self.run_main(es)
        self.assert_failed_untouched(code, out, es, original)

    def test_non_string_id_is_rejected(self):
        self.image("a.png")
        original = article(article_id="123", body="![A](./images/a.png)")
        es = self.write(self.es / "x.md", original)
        code, out = self.run_main(es)
        self.assert_failed_untouched(code, out, es, original)

    def test_id_with_path_characters_is_rejected(self):
        self.image("a.png")
        original = article(article_id='"../otro-articulo"', body="![A](./images/a.png)")
        es = self.write(self.es / "x.md", original)
        code, out = self.run_main(es)
        self.assert_failed_untouched(code, out, es, original)

    # El campo image: solo cambia cuando hay una portada local procesada

    def test_empty_cover_is_left_untouched(self):
        self.image("a.png")
        es = self.write(self.es / f"{ID}.md", article(image='""', body="![A](./images/a.png)"))
        code, out = self.run_main(es)
        self.assertEqual(code, 0, out)
        self.assertIn('image: ""', es.read_text())

    def test_remote_cover_is_left_untouched(self):
        self.image("a.png")
        remote = '"https://cdn.deephacking.tech/i/posts/otro/otro-0.webp"'
        es = self.write(self.es / f"{ID}.md", article(image=remote, body="![A](./images/a.png)"))
        code, out = self.run_main(es)
        self.assertEqual(code, 0, out)
        self.assertIn(f"image: {remote}", es.read_text())

    def test_image_line_in_body_is_left_untouched(self):
        self.image("portada.png")
        body = "```yaml\nservices:\n  web:\nimage: nginx:latest\n```"
        es = self.write(self.es / f"{ID}.md", article(body=body))
        code, out = self.run_main(es)
        self.assertEqual(code, 0, out)
        text = es.read_text()
        self.assertIn("image: nginx:latest", text)
        self.assertIn(f'image: "{self.url(0, "webp")}"', text)

    def test_cover_also_used_in_body(self):
        self.image("portada.png")
        es = self.write(self.es / f"{ID}.md", article(body="![P](./images/portada.png)"))
        code, out = self.run_main(es)
        self.assertEqual(code, 0, out)
        text = es.read_text()
        self.assertIn(f'image: "{self.url(0, "webp")}"', text)
        self.assertIn(f"![P]({self.url(1)})", text)
        self.assertNotIn("./images/", text)

    def test_translation_reuses_cover_already_on_cdn(self):
        shutil.rmtree(self.images)
        self.cdn.existing.add(f"posts/{ID}/{ID}-0.webp")
        en = self.write(self.en / "test-article.md", article(lang="en", body="Texto"))
        code, out = self.run_main(en)
        self.assertEqual(code, 0, out)
        self.assertIn(f'image: "{self.url(0, "webp")}"', en.read_text())

    def test_local_cover_missing_everywhere_is_an_error(self):
        shutil.rmtree(self.images)
        original = article(lang="en", body="Texto")
        en = self.write(self.en / "test-article.md", original)
        code, out = self.run_main(en)
        self.assertEqual(code, 1, out)
        self.assertEqual(en.read_text(), original)

    # Código, formatos y conversión

    def test_image_examples_inside_code_are_ignored(self):
        self.image("a.png")
        body = (
            "```markdown\n![Ejemplo](./images/imagen-1.png)\n```\n\n"
            "Usa `![alt](./images/x.png)` para las imágenes.\n\n![A](./images/a.png)"
        )
        es = self.write(self.es / f"{ID}.md", article(image='""', body=body))
        code, out = self.run_main(es)
        self.assertEqual(code, 0, out)
        text = es.read_text()
        self.assertIn("![Ejemplo](./images/imagen-1.png)", text)
        self.assertIn("`![alt](./images/x.png)`", text)
        self.assertIn(f"![A]({self.url(1)})", text)

    def test_backticks_in_alt_text_still_an_image(self):
        self.image("c.png")
        es = self.write(self.es / f"{ID}.md", article(image='""', body="![salida de `whoami`](./images/c.png)"))
        code, out = self.run_main(es)
        self.assertEqual(code, 0, out)
        self.assertIn(f"![salida de `whoami`]({self.url(1)})", es.read_text())

    def test_longer_closing_fence_ends_the_code_block(self):
        self.image("c.png")
        body = "````md\n![ej](./images/no-existe.png)\n`````\n\n![C](./images/c.png)"
        es = self.write(self.es / f"{ID}.md", article(image='""', body=body))
        code, out = self.run_main(es)
        self.assertEqual(code, 0, out)
        text = es.read_text()
        self.assertIn("![ej](./images/no-existe.png)", text)
        self.assertIn(f"![C]({self.url(1)})", text)

    def test_avif_with_compatible_brand_is_accepted(self):
        avif = (32).to_bytes(4, "big") + b"ftypmif1" + b"\x00" * 4 + b"mif1avifmiaf" + b"\x00" * 16
        heic = (24).to_bytes(4, "big") + b"ftypheic" + b"\x00" * 4 + b"mif1heic" + b"\x00" * 16
        self.assertEqual(pi.detect_image_format(self.image("a.avif", avif)), "avif")
        with self.assertRaises(pi.ProcessingError):
            pi.detect_image_format(self.image("b.heic", heic))

    def test_conversion_without_a_single_output_is_an_error(self):
        def multi_frame(args):
            out = Path(args[-1].split(":", 1)[1])
            out.with_name(out.stem + "-0" + out.suffix).write_bytes(b"frame")
        self.image("a.png")
        original = article(image='""', body="![A](./images/a.png)")
        es = self.write(self.es / f"{ID}.md", original)
        with mock.patch.object(pi, "run_magick", multi_frame):
            code, out = self.run_main(es)
        self.assert_failed_untouched(code, out, es, original)

    def test_output_in_the_wrong_format_is_an_error(self):
        """Sin codificador AVIF, ImageMagick escribe la imagen en su formato original."""
        def no_avif_encoder(args):
            Path(args[-1].split(":", 1)[1]).write_bytes(PNG)
        self.image("a.png")
        original = article(image='""', body="![A](./images/a.png)")
        es = self.write(self.es / f"{ID}.md", original)
        with mock.patch.object(pi, "run_magick", no_avif_encoder):
            code, out = self.run_main(es)
        self.assert_failed_untouched(code, out, es, original)
        self.assertIn("libheif-plugin-aomenc", out)

    def test_imagemagick_does_not_see_the_token(self):
        with mock.patch.dict(os.environ, {"CDN_UPLOAD_TOKEN": "SECRETO"}), \
                mock.patch.object(pi, "run_magick", REAL_RUN_MAGICK), \
                mock.patch.object(pi.subprocess, "run") as run:
            pi.optimize_content(Path("/tmp/source-0"), "png", Path("/tmp/out.avif"))
        env = run.call_args.kwargs["env"]
        self.assertNotIn("SECRETO", " ".join(env.values()))
        self.assertIn("PATH", env)

    # Modo validación y llamada a ImageMagick

    def test_dry_run_neither_uploads_nor_writes(self):
        self.image("portada.png")
        self.image("a.png")
        original = article(body="![A](./images/a.png)")
        es = self.write(self.es / f"{ID}.md", original)
        with mock.patch.object(pi, "DRY_RUN", True):
            code, out = self.run_main(es)
        self.assertEqual(code, 0, out)
        self.assertEqual(es.read_text(), original)
        self.assertTrue(self.images.exists())
        self.assertEqual(self.cdn.uploaded, [])

    def test_imagemagick_gets_explicit_coder_and_limits(self):
        with mock.patch.object(pi, "run_magick", REAL_RUN_MAGICK), \
                mock.patch.object(pi.subprocess, "run") as run:
            pi.optimize_content(Path("/tmp/source-0"), "png", Path("/tmp/out.avif"))
            pi.optimize_cover(Path("/tmp/source-1"), "jpeg", Path("/tmp/out.webp"))
        content_args, cover_args = (c.args[0] for c in run.call_args_list)
        self.assertEqual(content_args[0], "convert")
        self.assertIn("-limit", content_args)
        self.assertIn("png:/tmp/source-0", content_args)
        self.assertEqual(content_args[-1], "avif:/tmp/out.avif")
        self.assertIn("jpeg:/tmp/source-1", cover_args)
        self.assertEqual(cover_args[-1], "webp:/tmp/out.webp")


@unittest.skipUnless(shutil.which("convert"), "ImageMagick (convert) no está instalado")
class RealImageMagickTest(unittest.TestCase):
    def test_converts_png_to_avif_and_webp(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            src = tmp / "source-0"
            subprocess.run(["convert", "-size", "64x48", "xc:red", f"png:{src}"], check=True)
            self.assertEqual(pi.detect_image_format(src), "png")
            avif, webp = tmp / "out.avif", tmp / "out.webp"
            pi.optimize_content(src, "png", avif)
            pi.optimize_cover(src, "png", webp)
            self.assertEqual(pi.detect_image_format(avif), "avif")
            self.assertEqual(pi.detect_image_format(webp), "webp")

    def test_png_coder_refuses_a_disguised_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "source-0"
            src.write_bytes(b"\x89PNG\r\n\x1a\n" + b"%!PS-Adobe-3.0\n" * 4)
            with self.assertRaises(subprocess.CalledProcessError):
                pi.optimize_content(src, "png", Path(tmp) / "out.avif")


if __name__ == "__main__":
    unittest.main()
