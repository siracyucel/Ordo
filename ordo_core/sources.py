"""Register course sources and handle their pixel geometry.

Photos and PDF pages are registered by content hash. Each page has a frame: the upright, full-
resolution image that stored boxes refer to. Agents see a scaled working image, the view; their
boxes are mapped to the frame, and crops are cut from the original source.
"""

from __future__ import annotations

import json
import math
import os
import re
import secrets
import stat
from contextlib import closing, contextmanager
from ctypes import c_double
from fractions import Fraction
from hashlib import sha256
from io import BytesIO
from pathlib import Path

import pypdfium2 as pdfium
import pypdfium2.raw as pdfium_c
from PIL import Image, ImageDraw, ImageOps, UnidentifiedImageError

from .common import Error, atomic_write, safe

FORMATS = {".jpg": "JPEG", ".jpeg": "JPEG", ".png": "PNG", ".webp": "WEBP", ".pdf": "PDF"}
HEIF_EXTENSIONS = {".heic", ".heif"}
# File type brands that mark a HEIC or HEIF file, whatever its extension.
HEIF_BRANDS = {b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1", b"msf1"}
# Longest side, in pixels, of a working image or crop, of a rendered PDF frame, and of an
# output figure.
VIEW_LIMIT = 1568
FRAME_LIMIT = 7000
FIGURE_LIMIT = 2400
# Ordo rotations are clockwise; Pillow's ROTATE_* constants turn counterclockwise.
ROTATIONS = {
    90: Image.Transpose.ROTATE_270,
    180: Image.Transpose.ROTATE_180,
    270: Image.Transpose.ROTATE_90,
}


def _msg(lang, tr, en):
    """Return the Turkish or English text for the given language."""
    return en if lang == "en" else tr


def natural_key(name):
    """Return a sort key that orders numbers by value, so page2 comes before page10."""
    parts = re.split(r"([0-9]+)", name.casefold())
    return tuple(
        (0, int(part)) if i % 2 else (1, part) for i, part in enumerate(parts) if part
    ), name


def source_for(course, page_id):
    """Return the ID and record of a page's source."""
    source_id = course["pages"][page_id]["sources"][0]
    return source_id, course["sources"][source_id]


def _digest(path):
    """Return the SHA-256 of a regular file."""
    if not stat.S_ISREG(path.stat().st_mode):
        raise OSError(f"Not a regular file: {path}")
    with path.open("rb") as stream:
        digest = sha256()
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _changed(lang):
    """Return the message for an input whose contents no longer match its record."""
    return _msg(
        lang,
        "Dosyanın içeriği değişmiş. Özgün dosyayı geri koyun veya yeni dosyayı başka bir adla ekleyin.",
        "The file contents changed. Restore the original file or add the new file under a different name.",
    )


def verify_source(root, source, lang="en"):
    """Check that a source file exists with its recorded digest and return its path."""
    relative = source["path"]
    path = safe(root, relative)
    try:
        digest = _digest(path)
    except FileNotFoundError as error:
        raise Error(
            relative, _msg(lang, "Kaynak dosya eksik.", "Source file is missing.")
        ) from error
    except OSError as error:
        raise Error(
            relative, _msg(lang, "Kaynak dosya okunamadı.", "Source file could not be read.")
        ) from error
    if digest != source["sha256"]:
        raise Error(relative, _changed(lang))
    return path


def _heif_message(lang):
    """Return the message for an unsupported HEIC or HEIF file."""
    return _msg(
        lang,
        "HEIC/HEIF desteklenmiyor. Özgün dosyayı saklayıp tam çözünürlüklü JPEG veya PNG kopyası dışa aktarın.",
        "HEIC/HEIF is unsupported. Keep the original and export a full-resolution JPEG or PNG copy.",
    )


def _bad_photo(lang):
    """Return the message for a photo that cannot be decoded."""
    return _msg(
        lang,
        "Fotoğraf okunamadı. Geçerli bir kopya ekleyin.",
        "The photo could not be read. Add a valid copy.",
    )


def _wrong_extension(lang):
    """Return the message for a file whose contents do not match its extension."""
    return _msg(
        lang,
        "Dosya içeriği uzantısıyla eşleşmiyor.",
        "The file contents do not match its extension.",
    )


def _check_signature(path, expected, lang):
    """Reject HEIF files, PDFs with a photo extension, and photos with a .pdf extension."""
    with path.open("rb") as stream:
        header = stream.read(1024)

    # An ISO media file starts with an ftyp box that lists its brands.
    if len(header) >= 12 and header[4:8] == b"ftyp":
        length = int.from_bytes(header[:4], "big")
        brands = [
            header[8:12],
            *(header[i : i + 4] for i in range(16, min(length, len(header)), 4)),
        ]
        if HEIF_BRANDS.intersection(brands):
            raise Error(path.name, _heif_message(lang))

    if b"%PDF-" in header and expected != "PDF":
        if header.lstrip().startswith(b"%PDF-"):
            raise Error(path.name, _wrong_extension(lang))

    # A file named .pdf that Pillow can open is a photo.
    if expected == "PDF":
        try:
            with Image.open(path):
                raise Error(path.name, _wrong_extension(lang))
        except UnidentifiedImageError:
            pass


def _photo(path, lang, *, expected=None, rot=0):
    """Open a photo upright and return it with its EXIF orientation.

    The image follows its EXIF orientation, is turned clockwise by rot, is converted to RGB or
    grayscale, and is flattened onto white if it has transparency.

    Raises:
        Error: The file is not a readable single-frame photo of the expected format.
    """
    try:
        if expected:
            _check_signature(path, expected, lang)
        with Image.open(path) as original:
            if expected and original.format != expected:
                raise Error(path.name, _wrong_extension(lang))
            if getattr(original, "n_frames", 1) != 1:
                raise Error(
                    path.name,
                    _msg(
                        lang,
                        "Yalnızca tek kareli fotoğraf desteklenir.",
                        "Only single-frame photos are supported.",
                    ),
                )
            original.load()
            # EXIF tag 274 is Orientation; 1 means upright.
            orientation = original.getexif().get(274, 1)
            image = ImageOps.exif_transpose(original)

        # Scale 16-bit samples to 8 bits.
        if image.mode.startswith("I;16") or image.mode == "I":
            image = image.convert("I").point(lambda sample: sample * (1 / 257)).convert("L")
        if "A" in image.getbands() or "transparency" in image.info:
            rgba = image.convert("RGBA")
            image = Image.new("RGB", rgba.size, "white")
            image.paste(rgba, mask=rgba.getchannel("A"))
        elif image.mode not in {"RGB", "L"}:
            image = image.convert("RGB")
        # Drop metadata such as EXIF and ICC profiles from the derived images.
        image.info.clear()
        return (image.transpose(ROTATIONS[rot]) if rot else image), orientation
    except Error:
        raise
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as error:
        raise Error(path.name, _bad_photo(lang)) from error


@contextmanager
def _pdf(path, lang):
    """Open a PDF with its form fields, as a context manager.

    Raises:
        Error: The PDF needs a password, uses an XFA form, or cannot be read.
    """
    try:
        _check_signature(path, "PDF", lang)
        with pdfium.PdfDocument(path) as document:
            if document.get_formtype() in (
                pdfium_c.FORMTYPE_XFA_FULL,
                pdfium_c.FORMTYPE_XFA_FOREGROUND,
            ):
                raise Error(
                    path.name,
                    _msg(
                        lang,
                        "XFA formu desteklenmiyor. PDF okuyucunuzda formu düzleştirip yeni kopyayı ekleyin.",
                        "XFA forms are unsupported. Flatten the form in your PDF reader and add the new copy.",
                    ),
                )
            document.init_forms()
            yield document
    except pdfium.PdfiumError as error:
        if error.err_code == pdfium_c.FPDF_ERR_PASSWORD:
            message = _msg(
                lang,
                "PDF açılış parolası gerektiriyor. PDF okuyucunuzda parolasız bir kopya oluşturup ekleyin.",
                "The PDF requires a password to open. Save an unprotected copy in your PDF reader and add it.",
            )
        else:
            message = _msg(
                lang,
                "PDF okunamadı. Geçerli bir kopya ekleyin.",
                "The PDF could not be read. Add a valid copy.",
            )
        raise Error(path.name, message) from error


def _container_transform(obj):
    """Return the combined matrix of the form objects that contain a page object."""
    matrix = pdfium.PdfMatrix()
    container = obj.container
    while container is not None:
        matrix = matrix.multiply(container.get_matrix())
        container = container.container
    return matrix


def _intersects(a, b):
    """Return whether two (left, bottom, right, top) rectangles overlap."""
    return a[0] < b[2] and a[2] > b[0] and a[1] < b[3] and a[3] > b[1]


def _annotation_overlaps(page, bounds):
    """Return whether a visible annotation overlaps the bounds."""
    hidden = (
        pdfium_c.FPDF_ANNOT_FLAG_HIDDEN
        | pdfium_c.FPDF_ANNOT_FLAG_INVISIBLE
        | pdfium_c.FPDF_ANNOT_FLAG_NOVIEW
    )
    for index in range(pdfium_c.FPDFPage_GetAnnotCount(page)):
        annot = pdfium_c.FPDFPage_GetAnnot(page, index)
        if not annot:
            continue
        try:
            rect = pdfium_c.FS_RECTF()
            if (
                not pdfium_c.FPDFAnnot_GetFlags(annot) & hidden
                and pdfium_c.FPDFAnnot_GetRect(annot, rect)
                and _intersects(bounds, (rect.left, rect.bottom, rect.right, rect.top))
            ):
                return True
        finally:
            pdfium_c.FPDFPage_CloseAnnot(annot)
    return False


def _pdf_content(page, bounds=None):
    """Inspect the objects of a PDF page, or only those inside bounds.

    Vector content is detected only when bounds is given.

    Returns:
        The highest resolution of an embedded image in DPI, whether vector content or a visible
        annotation is present, and the text layer: none, native, or invisible_ocr.
    """
    image_dpi = 0
    has_vector = False
    text_layer = "none"
    for obj in page.get_objects():
        # Form XObjects are containers; their objects are listed separately.
        if obj.type == pdfium_c.FPDF_PAGEOBJ_FORM:
            continue

        # Invisible text is usually an OCR layer over a scanned image.
        if obj.type == pdfium_c.FPDF_PAGEOBJ_TEXT:
            mode = pdfium_c.FPDFTextObj_GetTextRenderMode(obj)
            if mode in {pdfium_c.FPDF_TEXTRENDERMODE_INVISIBLE, pdfium_c.FPDF_TEXTRENDERMODE_CLIP}:
                if text_layer == "none":
                    text_layer = "invisible_ocr"
                continue
            text_layer = "native"

        if bounds is None and obj.type != pdfium_c.FPDF_PAGEOBJ_IMAGE:
            continue
        matrix = _container_transform(obj)
        if bounds is not None and not _intersects(bounds, matrix.on_rect(*obj.get_bounds())):
            continue
        if obj.type != pdfium_c.FPDF_PAGEOBJ_IMAGE:
            has_vector = True
            continue

        # An image's resolution is its pixel count per inch of its size on the page.
        width, height = obj.get_px_size()
        transform = obj.get_matrix().multiply(matrix)
        lengths = (math.hypot(transform.a, transform.b), math.hypot(transform.c, transform.d))
        for pixels, points in zip((width, height), lengths, strict=True):
            if points > 0:
                image_dpi = max(image_dpi, 72 * pixels / points)

    if bounds is not None and not has_vector:
        has_vector = _annotation_overlaps(page, bounds)
    return image_dpi, has_vector, text_layer


def _page_points(page, rot):
    """Return the page width and height in points after rotation."""
    width, height = page.get_size()
    if not all(math.isfinite(dimension) and dimension > 0 for dimension in (width, height)):
        raise ValueError("Invalid PDF page dimensions")
    return (height, width) if rot in (90, 270) else (width, height)


def _render_frame(page, dpi, rot=0):
    """Render a PDF page with its annotations at dpi, turned clockwise by rot."""
    with closing(page.render(scale=dpi / 72, rotation=rot, draw_annots=True)) as bitmap:
        return bitmap.to_pil().copy()


def _derived(source):
    """Return the course-relative path of the stored frame of a PDF page."""
    return f".ordo/derived/{source['sha256'][:16]}/p{source['page']:04d}.png"


def _write_png(path, image):
    """Write an image as PNG, atomically, and return the file's SHA-256."""
    with BytesIO() as buffer:
        image.save(buffer, format="PNG")
        data = buffer.getvalue()
    atomic_write(path, data)
    return sha256(data).hexdigest()


def _register_pdf_page(root, source, page):
    """Render and store the frame of a PDF page, and record its size, DPI, and text layer.

    The frame uses at least 300 DPI, or the resolution of the sharpest embedded image, but its
    longest side stays within FRAME_LIMIT.
    """
    points = max(_page_points(page, 0))
    image_dpi, _, text_layer = _pdf_content(page)
    dpi = min(max(300, image_dpi), 72 * FRAME_LIMIT / points)
    # Floating-point rounding can put the longest side one pixel over the limit.
    if math.ceil(points * (dpi / 72)) > FRAME_LIMIT:
        dpi = math.nextafter(dpi, 0)

    image = _render_frame(page, dpi)
    source.update(dpi=dpi, width=image.width, height=image.height, text_layer=text_layer)
    source.update(
        derived_sha256=_write_png(safe(root, _derived(source)), image),
        pdfium_version=str(pdfium.PDFIUM_INFO),
    )


def _selection_options(files, options, lang):
    """Group --pages values by PDF file name.

    The short form without a file name is allowed only when input/ has a single PDF.
    """
    pdfs = [path.name for path in files if path.suffix.lower() == ".pdf"]
    selected = {}
    skipped = []
    for arg in options:
        if ":" in arg:
            name, selection = arg.split(":", 1)
        elif len(pdfs) == 1:
            name, selection = pdfs[0], arg
        else:
            listed = ", ".join(pdfs)
            raise Error(
                "pages",
                _msg(
                    lang,
                    f'Kısa --pages biçimi tek PDF gerektirir. PDF dosyaları: {listed}. --pages "<dosya_adı>:<aralık>" kullanın.',
                    f'The short --pages form requires one PDF. PDF files: {listed}. Use --pages "<filename>:<range>".',
                ),
            )
        if name not in pdfs:
            skipped.append(
                {
                    "path": name,
                    "message": _msg(
                        lang,
                        "Seçimdeki dosya input/ içinde yok veya PDF değil.",
                        "The selected file is missing from input/ or is not a PDF.",
                    ),
                }
            )
            continue
        selected.setdefault(name, []).append(selection)
    return selected, skipped


def _pdf_pages(path, count, selections, lang, pdf_count):
    """Return the page numbers to register for one PDF.

    Without a selection, a PDF longer than 30 pages is refused, so that the user chooses pages.
    """
    if not selections:
        if count > 30:
            all_form = " veya `--pages all`" if pdf_count == 1 else ""
            en_all_form = " or `--pages all`" if pdf_count == 1 else ""
            raise Error(
                path.name,
                _msg(
                    lang,
                    f'PDF {count} sayfa. `--pages "{path.name}:<seçim>"` veya `--pages "{path.name}:all"`{all_form} kullanın.',
                    f'The PDF has {count} pages. Use `--pages "{path.name}:<selection>"` or `--pages "{path.name}:all"`{en_all_form}.',
                ),
            )
        return range(1, count + 1)

    pages = set()
    for selection in selections:
        if selection.strip() == "all":
            pages.update(range(1, count + 1))
            continue
        for item in selection.split(","):
            match = re.fullmatch(r"\s*([0-9]+)\s*(?:-\s*([0-9]+)\s*)?", item)
            # Refuse very long numbers before converting them.
            if not match or max(len(match[1]), len(match[2] or "")) > 15:
                raise Error(
                    path.name,
                    _msg(
                        lang, f"Geçersiz sayfa seçimi: {item}.", f"Invalid page selection: {item}."
                    ),
                )
            start, end = int(match[1]), int(match[2] or match[1])
            if not 1 <= start <= end <= count:
                raise Error(
                    path.name,
                    _msg(
                        lang,
                        f"Geçersiz sayfa aralığı: {item}. Fiziksel sayfalar 1–{count} arasındadır.",
                        f"Invalid page range: {item}. Physical pages are numbered 1–{count}.",
                    ),
                )
            pages.update(range(start, end + 1))
    return sorted(pages)


def _input_files(root, lang):
    """Return the entries of input/ in natural order.

    Folders are skipped. Links are kept, so that ingest can report them.
    """
    folder = safe(root, "input")
    if not folder.is_dir():
        raise Error("input/", _msg(lang, "input/ bulunamadı", "input/ was not found"))
    entries = []
    for entry in folder.iterdir():
        info = entry.lstat()
        if (
            not stat.S_ISDIR(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            entries.append(entry)
    return sorted(entries, key=lambda entry: natural_key(entry.name))


def reconcile(root, course):
    """Follow input files that were renamed without changing their contents.

    Returns:
        The renamed paths, each with its previous path.
    """
    lang = course.get("ui_lang", "en")
    if not safe(root, "input").is_dir():
        return []

    # Group the registered sources whose files are gone by content hash.
    entries = _input_files(root, lang)
    current_paths = {f"input/{entry.name}" for entry in entries}
    missing = {}
    for record in course["sources"].values():
        try:
            safe(root, record["path"])
        except Error:
            continue
        if record["path"] not in current_paths:
            missing.setdefault(record["sha256"], []).append(record)
    if not missing:
        return []

    # Match unregistered files of the same format to them by hash.
    registered = {record["path"] for record in course["sources"].values()}
    updates = []
    for entry in entries:
        relative = f"input/{entry.name}"
        expected = FORMATS.get(entry.suffix.lower())
        if relative in registered or not expected:
            continue
        try:
            digest = _digest(safe(root, relative))
        except (OSError, Error):
            continue
        records = missing.get(digest)
        if not records:
            continue
        old_path = records[0]["path"]
        if FORMATS.get(Path(old_path).suffix.lower()) != expected:
            continue
        # Keep the original name for page order, so renaming does not reorder pages.
        for record in records:
            record.setdefault("order_name", Path(record["path"]).name)
            record["path"] = relative
        del missing[digest]
        updates.append({"path": relative, "previous_path": old_path})
        if not missing:
            break
    return updates


def _register(course, source):
    """Add a source and its page to the course and return the new page ID.

    IDs start with the first 10 hex digits of the content hash and grow longer only on a collision.
    """
    suffix = f"_p{source['page']:04d}" if "page" in source else ""
    for length in range(10, 65):
        key = f"{source['sha256'][:length]}{suffix}"
        source_id = f"src_{key}"
        if source_id not in course["sources"]:
            break
    page_id = f"pg_{key}"
    course["sources"][source_id] = source
    course["pages"][page_id] = {"sources": [source_id]}
    return page_id


def _page_sort_key(course, page_id):
    """Sort pages by file name, using the original name of a renamed file, then by PDF page."""
    _, source = source_for(course, page_id)
    return natural_key(source.get("order_name", Path(source["path"]).name)), source.get("page", 0)


def ingest(root, course, selections=()):
    """Register new files from input/ and return the selected pages.

    A file already registered with the same contents is selected again. Unsupported files, changed
    files, and duplicates under another name are skipped with a reason.
    """
    lang = course.get("ui_lang", "en")
    entries = _input_files(root, lang)
    options, skipped = _selection_options(entries, selections or (), lang)
    renamed = reconcile(root, course)

    # Index the registered sources by path and by hash (then by PDF page number).
    paths = {}
    hashes = {}
    for page_id in course["pages"]:
        _, source = source_for(course, page_id)
        paths[source["path"]] = source["sha256"]
        hashes.setdefault(source["sha256"], {})[source.get("page")] = page_id

    added = []
    selected = []
    pdf_count = sum(path.suffix.lower() == ".pdf" for path in entries)
    for entry in entries:
        relative = f"input/{entry.name}"
        expected = FORMATS.get(entry.suffix.lower())
        try:
            path = safe(root, relative)
            if entry.suffix.lower() in HEIF_EXTENSIONS:
                raise Error(relative, _heif_message(lang))
            if not expected:
                raise Error(
                    relative, _msg(lang, "Desteklenmeyen dosya biçimi.", "Unsupported file format.")
                )
            digest = _digest(path)
            if relative in paths and paths[relative] != digest:
                raise Error(relative, _changed(lang))

            # Pages already registered for these contents; a match under another name is a
            # duplicate.
            registered = hashes.setdefault(digest, {})
            if registered:
                _, old = source_for(course, next(iter(registered.values())))
                if FORMATS.get(Path(old["path"]).suffix.lower()) != expected:
                    raise Error(relative, _wrong_extension(lang))
                if old["path"] != relative:
                    raise Error(
                        relative,
                        _msg(
                            lang,
                            f"Yinelenen dosya. Kayıtlı kaynak: {old['path']}.",
                            f"Duplicate file. Registered source: {old['path']}.",
                        ),
                    )
            source = {"path": relative, "sha256": digest, "rot": 0}
            if expected == "PDF":
                if registered and "order_name" in old:
                    source["order_name"] = old["order_name"]
                with _pdf(path, lang) as document:
                    for number in _pdf_pages(
                        path, len(document), options.get(entry.name), lang, pdf_count
                    ):
                        if number in registered:
                            selected.append(registered[number])
                            continue
                        pdf_source = dict(source, page=number)
                        try:
                            with closing(document[number - 1]) as page:
                                _register_pdf_page(root, pdf_source, page)
                        except (pdfium.PdfiumError, ValueError, OSError):
                            skipped.append(
                                {
                                    "path": relative,
                                    "page": number,
                                    "message": _msg(
                                        lang,
                                        "PDF sayfası görüntüye dönüştürülemedi.",
                                        "The PDF page could not be rendered.",
                                    ),
                                }
                            )
                            continue
                        registered[number] = _register(course, pdf_source)
                        added.append(registered[number])
                        selected.append(registered[number])
            elif registered:
                selected.append(registered[None])
            else:
                image, orientation = _photo(path, lang, expected=expected)
                source.update(orientation=orientation, width=image.width, height=image.height)
                registered[None] = _register(course, source)
                added.append(registered[None])
                selected.append(registered[None])
        except Error as error:
            skipped.append({"path": relative, "message": str(error)})
        except (OSError, ValueError, Image.DecompressionBombError):
            skipped.append(
                {
                    "path": relative,
                    "message": _bad_photo(lang)
                    if expected != "PDF"
                    else _msg(
                        lang,
                        "PDF okunamadı. Geçerli bir kopya ekleyin.",
                        "The PDF could not be read. Add a valid copy.",
                    ),
                }
            )

    course["page_order"] = sorted(
        course["pages"], key=lambda page_id: _page_sort_key(course, page_id)
    )
    order = {page_id: index for index, page_id in enumerate(course["page_order"])}
    return {
        "pages": sorted(selected, key=order.__getitem__),
        "added": sorted(added, key=order.__getitem__),
        "skipped": skipped,
        "renamed": renamed,
        "warnings": []
        if selected
        else [_msg(lang, "İşlenebilir sayfa yok.", "There are no processable pages.")],
    }


def _fit(image, limit):
    """Scale an image down to fit limit; return the image and whether it was scaled."""
    width, height = image.size
    if max(width, height) <= limit:
        return image, False
    scale = limit / max(width, height)
    size = max(1, round(width * scale)), max(1, round(height * scale))
    return image.resize(size, Image.Resampling.LANCZOS), True


def _pdf_frame(root, source, path, lang):
    """Return the frame of a PDF page, from the stored PNG when its digest matches.

    Otherwise the page is rendered again. A new rendering that differs from the recorded digest is
    used but not stored, and a warning is returned.

    Returns:
        The image, its digest, the PDFium version, and a list of warnings.
    """
    derived_path = safe(root, _derived(source))
    expected = source.get("derived_sha256")

    # Reuse the stored frame when it is intact.
    if derived_path.is_file():
        digest = _digest(derived_path)
        if not expected or digest == expected:
            with Image.open(derived_path) as stored:
                if stored.size == (source["width"], source["height"]):
                    return (
                        stored.copy(),
                        digest,
                        source.get("pdfium_version", str(pdfium.PDFIUM_INFO)),
                        [],
                    )

    with _pdf(path, lang) as document, closing(document[source["page"] - 1]) as page:
        image = _render_frame(page, source["dpi"], source["rot"])
    if image.size != (source["width"], source["height"]):
        raise Error(
            source["path"],
            _msg(
                lang,
                "PDF çerçevesinin boyutu kayıttan farklı.",
                "The PDF frame dimensions differ from the record.",
            ),
        )

    with BytesIO() as buffer:
        image.save(buffer, format="PNG")
        data = buffer.getvalue()
    digest = sha256(data).hexdigest()
    version = str(pdfium.PDFIUM_INFO)
    warnings = []
    # A different PDFium version can render the page slightly differently.
    if expected and digest != expected:
        warnings.append(
            _msg(
                lang,
                f"{source['path']} s. {source['page']}: Yeniden üretilen PDF çerçevesi kayıtlı özetle eşleşmiyor.",
                f"{source['path']} p. {source['page']}: The regenerated PDF frame differs from the recorded digest.",
            )
        )
    else:
        atomic_write(derived_path, data)
    return image, digest, version, warnings


def _review_image(view, code):
    """Append a visual check below the source without covering or moving any page pixels."""
    footer = Image.new("RGB", (112, 16), "#18334a")
    draw = ImageDraw.Draw(footer)
    draw.text((4, 2), "ORDO", fill="white")
    for index, digit in enumerate(code):
        draw.text((38 + index * 12, 2), digit, fill="white")

    footer = footer.resize((336, 48), Image.Resampling.NEAREST)
    image = Image.new("RGB", (max(view.width, footer.width), view.height + footer.height), "white")
    image.paste(view)
    image.paste(footer, (0, view.height))
    return image


def make_view(root, course, page_id, run_id, *, limit=VIEW_LIMIT, review_task=None):
    """Write the working image of a page for a run and return its view record.

    The record holds the frame size and the scale between view and frame, which frame_box uses to
    map agent boxes.
    """
    lang = course.get("ui_lang", "en")
    source_id, source = source_for(course, page_id)
    path = verify_source(root, source, lang)
    extra = {}
    if "page" in source:
        image, digest, version, warnings = _pdf_frame(root, source, path, lang)
        extra.update(derived_sha256=digest, pdfium_version=version)
        if warnings:
            extra["warnings"] = warnings
    else:
        image, _ = _photo(path, lang, rot=source["rot"])

    view, _ = _fit(image, min(limit, VIEW_LIMIT))
    relative = f"work/{run_id}/view/{page_id}.png"
    output = view
    if review_task:
        # Keep the reader's view intact so its crops can still be traced to that image.
        code = f"{secrets.randbelow(1_000_000):06d}"
        extra.update(reader_view=relative, code_sha256=sha256(code.encode()).hexdigest())
        relative = f"work/{run_id}/view/{page_id}-{review_task}.png"
        output = _review_image(view, code)
        extra["content_size"] = list(view.size)
    digest = _write_png(safe(root, relative), output)
    return {
        "path": relative,
        "page_id": page_id,
        "of": source_id,
        "width": output.width,
        "height": output.height,
        "frame_width": image.width,
        "frame_height": image.height,
        "rot": source["rot"],
        "transform": {"x": image.width / view.width, "y": image.height / view.height},
        "scale": max(view.size) / max(image.size),
        "sha256": digest,
        **extra,
    }


def rotate(root, course, page_id, rot):
    """Set the clockwise rotation of a page and return its updated source record."""
    lang = course.get("ui_lang", "en")
    _, source = source_for(course, page_id)
    path = verify_source(root, source, lang)
    if rot not in {0, 90, 180, 270}:
        raise Error(
            "rot",
            _msg(
                lang, "Döndürme 0, 90, 180 veya 270 olmalı.", "Rotation must be 0, 90, 180 or 270."
            ),
        )

    if "page" in source:
        with _pdf(path, lang) as document, closing(document[source["page"] - 1]) as page:
            image = _render_frame(page, source["dpi"], rot)
        source.update(
            derived_sha256=_write_png(safe(root, _derived(source)), image),
            pdfium_version=str(pdfium.PDFIUM_INFO),
        )
    else:
        image, _ = _photo(path, lang, rot=rot)

    source.update(rot=rot, width=image.width, height=image.height)
    return source


def _box_values(box, width, height, path, lang):
    """Check that a [x, y, w, h] box lies within width x height and return exact fractions."""
    if (
        isinstance(box, (list, tuple))
        and len(box) == 4
        and all(type(value) in {int, float} for value in box)
        and all(-max(width, height) <= value <= max(width, height) for value in box)
    ):
        # Fractions keep the arithmetic exact; str() avoids binary float artifacts.
        x, y, w, h = (Fraction(str(value)) for value in box)
        if 0 <= x < x + w <= width and 0 <= y < y + h <= height:
            return x, y, w, h
    raise Error(
        path,
        _msg(
            lang,
            "Kutu x,y,w,h biçiminde, pozitif boyutlu ve görüntü sınırları içinde olmalı.",
            "The box must be x,y,w,h with positive dimensions and lie within the image.",
        ),
    )


def _map_edges(edges, view):
    """Map view edges to frame pixels, rounding outward, and return [x, y, w, h]."""
    left, top, right, bottom = edges
    width, height = view.get("content_size", (view["width"], view["height"]))
    scale_x = Fraction(view["frame_width"], width)
    scale_y = Fraction(view["frame_height"], height)
    x = math.floor(left * scale_x)
    y = math.floor(top * scale_y)
    return [x, y, math.ceil(right * scale_x) - x, math.ceil(bottom * scale_y) - y]


def frame_box(box, view, *, path="box", lang="en"):
    """Convert a box from working-image pixels to frame pixels."""
    content_size = view.get("content_size", (view["width"], view["height"]))
    x, y, width, height = _box_values(box, *content_size, path, lang)
    return _map_edges((x, y, x + width, y + height), view)


def _pdf_bounds(page, frame, box, rot):
    """Convert a frame box to PDF page coordinates (left, bottom, right, top)."""
    width, height = frame
    x, y, w, h = box
    points = []
    for px, py in ((x, y), (x + w, y + h)):
        page_x, page_y = c_double(), c_double()
        if not pdfium_c.FPDF_DeviceToPage(
            page, 0, 0, width, height, rot // 90, px, py, page_x, page_y
        ):
            raise pdfium.PdfiumError("Could not map bitmap coordinates to the PDF page")
        points.append((page_x.value, page_y.value))
    (x1, y1), (x2, y2) = points
    return min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)


def _render_pdf_region(page, source, box, limit):
    """Render one region of a PDF page at the resolution its content needs.

    Vector content, or a region without images, uses 600 DPI; otherwise the region uses the
    resolution of its embedded images. The result is limited to limit pixels.

    Returns:
        The image and whether it has less detail than the content needs.
    """
    rot = source["rot"]
    frame_w, frame_h = source["width"], source["height"]

    # Choose the resolution from the content inside the region.
    bounds = _pdf_bounds(page, (frame_w, frame_h), box, rot)
    image_dpi, vector, _ = _pdf_content(page, bounds)
    dpi = max(image_dpi, 600 if vector or not image_dpi else 0)

    # Scale so the region fits limit and the full page stays within 2**30 pixels per side.
    page_w, page_h = _page_points(page, rot)
    x, y, w, h = box
    region_side = max(page_w * w / frame_w, page_h * h / frame_h)
    scale = min(dpi / 72, limit / region_side, (2**30) / max(page_w, page_h))
    full_w = max(1, math.ceil(page_w * scale))
    full_h = max(1, math.ceil(page_h * scale))

    # The region's edges in the full-page bitmap at this scale.
    left, top = x * full_w // frame_w, y * full_h // frame_h
    right = math.ceil(Fraction((x + w) * full_w, frame_w))
    bottom = math.ceil(Fraction((y + h) * full_h, frame_h))
    # Allocate just the requested viewport, using the same page-to-device
    # transform as a full-page render at this scale.
    with closing(
        pdfium.PdfBitmap.new_native(right - left, bottom - top, format=pdfium_c.FPDFBitmap_BGR)
    ) as bitmap:
        bitmap.fill_rect((255, 255, 255, 255), 0, 0, right - left, bottom - top)
        args = (bitmap, page, -left, -top, full_w, full_h, rot // 90, pdfium_c.FPDF_ANNOT)
        pdfium_c.FPDF_RenderPageBitmap(*args)
        if page.formenv:
            pdfium_c.FPDF_FFLDraw(page.formenv, *args)
        image, reduced = _fit(bitmap.to_pil().copy(), limit)
    return image, reduced or scale < dpi / 72


def region(root, source, box, limit=VIEW_LIMIT, lang="en"):
    """Return a region of the frame, taken from the original source, up to limit pixels."""
    path = verify_source(root, source, lang)

    x, y, w, h = _box_values(box, source["width"], source["height"], "box", lang)
    frame = [int(x), int(y), int(w), int(h)]
    if frame != [x, y, w, h]:
        raise Error(
            "box",
            _msg(lang, "Çerçeve kutusu tamsayı olmalı.", "Frame box coordinates must be integers."),
        )

    if "page" in source:
        with _pdf(path, lang) as document, closing(document[source["page"] - 1]) as page:
            return _render_pdf_region(page, source, frame, limit)
    image, _ = _photo(path, lang, rot=source["rot"])
    x, y, w, h = frame
    return _fit(image.crop((x, y, x + w, y + h)), limit)


def figure(root, source, frame_box, path, lang="en"):
    """Save a region of the frame as a PNG image at path."""
    image, _ = region(root, source, frame_box, FIGURE_LIMIT, lang)
    _write_png(safe(root, path), image)


def crop(root, course, run_id, task_id, page_id, view, box, line_height=None):
    """Create a crop around a box in the working image and log it for the task.

    The crop adds a margin of one line height on each side, at least 20 view pixels, and is cut from
    the original source rather than from the working image.

    Returns:
        The crop record, which is also appended to the task's crop log.
    """
    lang = course.get("ui_lang", "en")
    source_id, source = source_for(course, page_id)

    # The crop must match the working image the agent is looking at.
    if view["rot"] != source["rot"]:
        raise Error("view", _msg(lang, "Görüntünün yönü değişti.", "The view orientation changed."))
    view_path = safe(root, view["path"])
    if not view_path.is_file() or _digest(view_path) != view["sha256"]:
        raise Error(
            "view",
            _msg(
                lang,
                "Çalışma görüntüsü eksik veya değiştirilmiş.",
                "The working image is missing or changed.",
            ),
        )
    # The margin is the line height if given, otherwise the box height, and at least 20.
    x, y, w, h = _box_values(box, view["width"], view["height"], "box", lang)
    margin = h
    if line_height is not None:
        if type(line_height) not in {int, float} or not 0 < line_height < math.inf:
            raise Error(
                "line-height",
                _msg(lang, "Satır yüksekliği pozitif olmalı.", "Line height must be positive."),
            )
        margin = Fraction(str(line_height))
    margin = max(20, margin)

    requested = _map_edges((x, y, x + w, y + h), view)
    padded = _map_edges(
        (
            max(0, x - margin),
            max(0, y - margin),
            min(view["width"], x + w + margin),
            min(view["height"], y + h + margin),
        ),
        view,
    )
    image, reduced = region(root, source, padded, VIEW_LIMIT, lang)

    folder = f"work/{run_id}/crops"
    log = safe(root, f"{folder}/{task_id}.jsonl")
    log.parent.mkdir(parents=True, exist_ok=True)

    # Reserve the next free crop name. O_EXCL makes this safe even if two crops run at the
    # same time.
    index = 1
    while True:
        relative = f"{folder}/{page_id}_c{index}.png"
        destination = safe(root, relative)
        try:
            handle = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            index += 1
            continue
        os.close(handle)
        break

    # Write the crop and append its record to the log; remove the reserved file on failure.
    try:
        digest = _write_png(destination, image)
        record = {
            "path": relative,
            "view": view["path"],
            "page_id": page_id,
            "of": source_id,
            "requested_frame_box": requested,
            "frame_box": padded,
            "size": list(image.size),
            "scale": max(image.size) / max(padded[2:]),
            "scale_x": image.width / padded[2],
            "scale_y": image.height / padded[3],
            "downscaled": reduced,
            "sha256": digest,
        }
        previous = log.read_bytes() if log.is_file() else b""
        atomic_write(
            log, previous + (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8")
        )
    except (OSError, ValueError):
        destination.unlink(missing_ok=True)
        raise
    return record
