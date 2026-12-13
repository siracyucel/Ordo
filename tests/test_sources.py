"""Cover source registration, PDF classification, rotation and crop geometry."""

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from PIL import Image, ImageChops

from ordo_core import sources
from ordo_core.common import Error


def pdf_stream(data, metadata=b""):
    """Return a PDF stream object with the given data and extra dictionary entries."""
    return (
        b"<< /Length "
        + str(len(data)).encode()
        + b" "
        + metadata
        + b" >>\nstream\n"
        + data
        + b"\nendstream"
    )


def write_pdf(path, objects):
    """Write a minimal PDF file whose numbered objects are given in order."""
    data = bytearray(b"%PDF-1.7\n%\xe2\xe3\xcf\xd3\n")
    offsets = [0]
    for number, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data.extend(f"{number} 0 obj\n".encode() + obj + b"\nendobj\n")
    xref = len(data)
    data.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode())
    for offset in offsets[1:]:
        data.extend(f"{offset:010} 00000 n \n".encode())
    data.extend(
        f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )
    path.write_bytes(data)


class SourceTests(unittest.TestCase):
    """Calls the sources module directly on an in-memory course."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.input = self.root / "input"
        self.input.mkdir()
        self.course = {"ui_lang": "en", "pages": {}, "sources": {}, "page_order": []}

    def report(self, options=()):
        """Ingest the input folder and return the result."""
        return sources.ingest(self.root, self.course, options)

    def source(self, page_id):
        """Return the source record of a page."""
        return sources.source_for(self.course, page_id)[1]

    def names(self):
        """Return the source file names in page order."""
        return [Path(self.source(page_id)["path"]).name for page_id in self.course["page_order"]]

    def test_natural_order_and_duplicate_rename(self):
        for number, name in enumerate(
            ("a10.png", "a2.png", "a02.png", "Straße1.png", "strasse1.png")
        ):
            Image.new("RGB", (16, 20), (number, 0, 0)).save(self.input / name)

        # Numbers sort by value, ignoring case.
        first = self.report()
        self.assertEqual(
            self.names(), ["a02.png", "a2.png", "a10.png", "Straße1.png", "strasse1.png"]
        )
        # A copy under another name is a duplicate.
        shutil.copyfile(self.input / "a2.png", self.input / "01.png")
        duplicate = self.report()
        self.assertEqual(duplicate["added"], [])
        self.assertIn("Duplicate", duplicate["skipped"][0]["message"])
        self.assertEqual(self.source(first["pages"][1])["path"], "input/a2.png")

        # When the original disappears, the copy is a rename and keeps the page's place.
        (self.input / "a2.png").unlink()
        renamed = self.report()
        self.assertEqual(renamed["pages"], first["pages"])
        self.assertEqual(
            renamed["renamed"], [{"path": "input/01.png", "previous_path": "input/a2.png"}]
        )
        self.assertEqual(
            self.names(), ["a02.png", "01.png", "a10.png", "Straße1.png", "strasse1.png"]
        )
        # Changing a registered file's contents is refused.
        Image.new("RGB", (4, 4)).save(self.input / "01.png")
        changed = self.report()
        self.assertIn("Restore the original", changed["skipped"][0]["message"])
        self.assertEqual(self.course["page_order"], first["pages"])

    def test_rejects_invalid_image_formats_and_partial_decodes(self):
        image = Image.new("RGB", (120, 200), "green")
        image.save(self.input / "valid.PNG")
        image.save(self.input / "wrong.webp", format="JPEG")
        image.save(self.input / "wrong.pdf", format="PNG")
        image.save(
            self.input / "animated.png",
            save_all=True,
            append_images=[Image.new("RGB", image.size, "blue")],
        )
        (self.input / "truncated.png").write_bytes((self.input / "valid.PNG").read_bytes()[:65])
        (self.input / "renamed.jpeg").write_bytes(b"\x00\x00\x00\x18ftypheic\0\0\0\0mif1heic")
        (self.input / "scan.heif").write_bytes(b"")
        (self.input / "notes.txt").write_text("notes")
        result = self.report()
        self.assertEqual(self.names(), ["valid.PNG"])
        reasons = {event["path"]: event["message"] for event in result["skipped"]}
        expected = {
            "animated.png": "single-frame",
            "renamed.jpeg": "HEIC/HEIF",
            "scan.heif": "HEIC/HEIF",
            "truncated.png": "valid copy",
            "wrong.webp": "extension",
            "wrong.pdf": "extension",
            "notes.txt": "Unsupported",
        }
        for name, reason in expected.items():
            self.assertIn(reason, reasons[f"input/{name}"])

    def test_mixed_camera_files_and_recovered_export(self):
        names = ["photo.JPG", "other.jpeg", "note.png", "board.webp"]
        for index, name in enumerate(names):
            Image.new("RGB", (50 + index, 40), "blue").save(self.input / name)
        jpeg = (self.input / "photo.JPG").read_bytes()
        (self.input / "cut.jpeg").write_bytes(jpeg[:-50])
        (self.input / "shot.heic").write_bytes(b"\0\0\0\x18ftypheic\0\0\0\0mif1heic")
        (self.input / "masked.jpg").write_bytes((self.input / "shot.heic").read_bytes())
        Image.new("RGB", (16, 16), "red").save(
            self.input / "film.webp",
            save_all=True,
            append_images=[Image.new("RGB", (16, 16), "green")],
        )
        first = self.report()
        self.assertCountEqual(self.names(), names)
        self.assertEqual(len(first["skipped"]), 4)
        Image.new("RGB", (80, 64), "gray").save(self.input / "shot.jpg")
        self.assertEqual(len(self.report()["added"]), 1)
        self.assertCountEqual(self.names(), [*names, "shot.jpg"])

    def test_exif_view_and_documented_crop_geometry(self):
        image = Image.new("RGB", (3136, 2048), "white")
        exif = image.getexif()
        # Orientation 6: the stored image must be turned 90 degrees clockwise.
        exif[274] = 6
        image.save(self.input / "notes.jpg", exif=exif)
        page = self.report()["pages"][0]
        registered = self.source(page)
        self.assertEqual(
            (registered["width"], registered["height"], registered["orientation"]), (2048, 3136, 6)
        )
        # The documented crop example: a box in the half-size view maps to the frame.
        view = sources.make_view(self.root, self.course, page, "run_a")
        self.assertEqual((view["width"], view["height"]), (1024, 1568))
        crop = sources.crop(
            self.root, self.course, "run_a", "t1", page, view, [190, 205, 45, 40], 52
        )
        self.assertEqual(crop["requested_frame_box"], [380, 410, 90, 80])
        self.assertEqual(crop["frame_box"], [276, 306, 298, 288])
        self.assertEqual(crop["size"], [298, 288])
        self.assertEqual(crop["scale"], 1)
        self.assertFalse(crop["downscaled"])
        self.assertEqual(json.loads((self.root / "work/run_a/crops/t1.jsonl").read_text()), crop)

        # After rotate, a crop from the old view is refused.
        sources.rotate(self.root, self.course, page, 90)
        rotated = sources.make_view(self.root, self.course, page, "run_b")
        self.assertEqual(
            (rotated["frame_width"], rotated["frame_height"], rotated["rot"]), (3136, 2048, 90)
        )
        self.assertRaises(
            Error, sources.crop, self.root, self.course, "run_a", "t1", page, view, [0, 0, 1, 1]
        )

    def make_pages(self, name, count):
        """Write a PDF with count empty pages to input/."""
        pages = b" ".join(f"{index} 0 R".encode() for index in range(3, 3 + count))
        write_pdf(
            self.input / name,
            [
                b"<< /Type /Catalog /Pages 2 0 R >>",
                b"<< /Type /Pages /Count " + str(count).encode() + b" /Kids [" + pages + b"] >>",
                *([b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 36 48] >>"] * count),
            ],
        )

    def test_pdf_selection_and_later_registration(self):
        # Selected pages are registered once; later selections add the rest in page order.
        self.make_pages("week 3.pdf", 4)
        first = self.report(["week 3.pdf:4,2", "week 3.pdf:2"])
        self.assertEqual([self.source(page)["page"] for page in first["pages"]], [2, 4])
        second = self.report(["1-3"])
        self.assertEqual([self.source(page)["page"] for page in second["pages"]], [1, 2, 3])
        self.assertEqual(self.course["page_order"][1::2], first["pages"])
        self.assertTrue(first["pages"][0].endswith("_p0002"))

        # With two PDFs the short form is refused, and a PDF over 30 pages needs a selection.
        self.make_pages("large.pdf", 31)
        with self.assertRaisesRegex(Error, "large.pdf, week 3.pdf"):
            self.report(["all"])
        result = self.report(["week 3.pdf:3-2"])
        errors = {item["path"]: item["message"] for item in result["skipped"]}
        self.assertIn("31 pages", errors["input/large.pdf"])
        self.assertIn("large.pdf:all", errors["input/large.pdf"])
        self.assertIn("range", errors["input/week 3.pdf"])
        self.assertEqual(len(self.report(["large.pdf:30-31"])["added"]), 2)

    def test_pdf_cropbox_both_rotations_and_vector_resolution(self):
        path = self.input / "vector.pdf"
        write_pdf(
            path,
            [
                b"<< /Type /Catalog /Pages 2 0 R >>",
                b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
                b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 220 160] /CropBox [20 30 180 130] /Rotate 90 /Contents 4 0 R >>",
                pdf_stream(b"1 0 0 rg 28 37 36 22 re f 0 0 1 rg 136 91 35 22 re f"),
            ],
        )
        result = self.report()
        self.assertFalse(result["skipped"])
        page_id = result["pages"][0]

        # At every rotation, a crop around the red square in the view finds it in the
        # source, rendered at vector resolution.
        for angle in (0, 90, 180, 270):
            source = sources.rotate(self.root, self.course, page_id, angle)
            view = sources.make_view(self.root, self.course, page_id, "run_a")
            with Image.open(self.root / view["path"]) as image:
                mask = image.getchannel("G").point(lambda value: 255 if value < 100 else 0)
                red = image.getchannel("R").point(lambda value: 255 if value > 220 else 0)
                left, top, right, bottom = ImageChops.multiply(mask, red).getbbox()
            box = [(left + right) // 2 - 10, (top + bottom) // 2 - 10, 20, 20]
            region, downscaled = sources.region(self.root, source, box)
            self.assertFalse(downscaled)
            self.assertGreaterEqual(region.width, 39)
            self.assertEqual(region.getpixel((region.width // 2, region.height // 2)), (255, 0, 0))

    def test_pdf_native_and_hidden_text_are_classified_without_content(self):
        for mode in (0, 3):
            write_pdf(
                self.input / f"text-{mode}.pdf",
                [
                    b"<< /Type /Catalog /Pages 2 0 R >>",
                    b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
                    b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 100 100] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
                    b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
                    pdf_stream(
                        f"BT /F1 12 Tf {mode} Tr 10 30 Td (The information layer) Tj ET".encode()
                    ),
                ],
            )
        report = self.report()
        self.assertEqual(
            [self.source(page)["text_layer"] for page in report["pages"]],
            ["native", "invisible_ocr"],
        )
        self.assertNotIn("information layer", json.dumps(self.course))

    def test_pdf_embedded_image_crop_can_exceed_capped_frame_resolution(self):
        write_pdf(
            self.input / "embedded.pdf",
            [
                b"<< /Type /Catalog /Pages 2 0 R >>",
                b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
                b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 1000 50] /Resources << /XObject << /Fm 5 0 R >> >> /Contents 4 0 R >>",
                pdf_stream(b"q 2 0 0 2 50 20 cm /Fm Do Q"),
                pdf_stream(
                    b"q 5 0 0 2.5 0 0 cm /Im Do Q",
                    b"/Type /XObject /Subtype /Form /BBox [0 0 5 2.5] /Resources << /XObject << /Im 6 0 R >> >>",
                ),
                pdf_stream(
                    bytes([0, 255]) * 10000,
                    b"/Type /XObject /Subtype /Image /Width 200 /Height 100 /ColorSpace /DeviceGray /BitsPerComponent 8",
                ),
            ],
        )
        result = self.report()
        self.assertEqual(result["skipped"], [])
        source = self.source(result["pages"][0])

        # The frame is capped at 7000 pixels, but a crop renders the embedded image at its
        # own resolution.
        self.assertEqual(source["width"], 7000)
        self.assertEqual(source["dpi"], 504)
        crop, downscaled = sources.region(self.root, source, [355, 179, 55, 27])
        self.assertFalse(downscaled)
        self.assertGreaterEqual(crop.width, 157)
        self.assertFalse(crop.getextrema() == ((255, 255), (255, 255), (255, 255)))
        page_id = result["pages"][0]
        sources.rotate(self.root, self.course, page_id, 90)
        view = sources.make_view(self.root, self.course, page_id, "run_rotated")
        self.assertEqual(view["height"], 1568)
        # The striped patch starts at (50,20) in page points. After rotation
        # its center is (157.5,385) on the capped 350-by-7000 frame.
        record = sources.crop(
            self.root,
            self.course,
            "run_rotated",
            "t1",
            page_id,
            view,
            [34, 84, 3, 4],
            line_height=4,
        )
        x, y, w, h = record["requested_frame_box"]
        self.assertTrue(x <= 157.5 <= x + w and y <= 385 <= y + h)
        ox, oy = record["frame_box"][:2]
        cx = round((157.5 - ox) * record["scale_x"])
        cy = round((385 - oy) * record["scale_y"])
        with Image.open(self.root / record["path"]) as image:
            strip = image.convert("L").crop((cx, cy - 20, cx + 1, cy + 20))
            low, high = strip.getextrema()
            self.assertLess(low, 80)
            self.assertGreater(high, 175)
        self.assertGreater(record["scale_y"], 2.7)

    def test_ink_appears_in_frame_and_source_region(self):
        write_pdf(
            self.input / "ink.pdf",
            [
                b"<< /Type /Catalog /Pages 2 0 R >>",
                b"<< /Type /Pages /Count 1 /Kids [3 0 R] >>",
                b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 144 144] /Annots [4 0 R] >>",
                b"<< /Type /Annot /Subtype /Ink /Rect [20 50 120 70] /InkList [[22 60 118 60]] /C [1 0 0] /BS << /W 4 >> /AP << /N 5 0 R >> >>",
                pdf_stream(
                    b"1 0 0 RG 4 w 2 10 m 98 10 l S",
                    b"/Type /XObject /Subtype /Form /BBox [0 0 100 20]",
                ),
            ],
        )
        # The ink annotation appears both in the working image and in a source region.
        page = self.report()["pages"][0]
        view = sources.make_view(self.root, self.course, page, "run_a")
        with Image.open(self.root / view["path"]) as bitmap:
            self.assertEqual(bitmap.getpixel((300, 350)), (255, 0, 0))
        crop, downscaled = sources.region(self.root, self.source(page), [280, 330, 40, 40])
        self.assertFalse(downscaled)
        self.assertEqual(crop.size, (80, 80))
        self.assertEqual(crop.getpixel((40, 40)), (255, 0, 0))
