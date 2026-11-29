from io import BytesIO
from pathlib import Path
import time
import fitz
from PIL import Image
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer

DOWNLOADS_DIR = Path.home() / "Downloads"
OUTPUT_DIR = Path.home() / "Documents" / "Compressed_PDFs"

TRIGGER_SIZE_BYTES = 14 * 1024 * 1024   # Trigger only when downloaded PDF > 14 MB
TARGET_MAX_BYTES = 14 * 1024 * 1024     # Compressed file must stay strictly under 14 MB
MIN_IMAGE_WIDTH_TO_RESIZE = 200

# Progressive (max_width, jpeg_quality) passes from gentler to stronger compression
COMPRESSION_PROFILES: list[tuple[int, int]] = [
    (1240, 75),
    (1024, 62),
    (900, 50),
    (768, 40),
    (600, 32),
]


def wait_until_download_finishes(file_path: Path, timeout_sec: int = 30) -> bool:
    """Wait until browser temporary download files finish and size stabilizes."""
    deadline = time.time() + timeout_sec
    last_size = -1

    while time.time() < deadline:
        if file_path.name.endswith((".crdownload", ".part", ".tmp")):
            time.sleep(0.5)
            continue

        if not file_path.exists():
            time.sleep(0.5)
            continue

        current_size = file_path.stat().st_size
        if current_size > 0 and current_size == last_size:
            return True

        last_size = current_size
        time.sleep(0.5)

    return file_path.exists() and file_path.stat().st_size > 0


def compress_single_pass(
    input_path: Path,
    output_path: Path,
    max_width: int,
    jpeg_quality: int,
) -> tuple[int, int]:
    """Compress embedded images while keeping selectable text and vector elements."""
    doc = fitz.open(str(input_path))
    replaced_images = 0

    try:
        for page_index in range(len(doc)):
            page = doc[page_index]
            image_list = page.get_images(full=True)

            for img_info in image_list:
                xref = img_info[0]
                base_image = doc.extract_image(xref)
                if not base_image:
                    continue

                raw_bytes = base_image.get("image")
                width = base_image.get("width", 0)
                height = base_image.get("height", 0)
                if not raw_bytes or width == 0 or height == 0:
                    continue

                try:
                    pil_img = Image.open(BytesIO(raw_bytes))
                except Exception:
                    continue

                if pil_img.mode == "RGBA":
                    bg = Image.new("RGB", pil_img.size, (255, 255, 255))
                    bg.paste(pil_img, mask=pil_img.split()[3])
                    pil_img = bg
                elif pil_img.mode not in ("RGB", "L"):
                    pil_img = pil_img.convert("RGB")

                cur_w, cur_h = pil_img.size
                if cur_w >= MIN_IMAGE_WIDTH_TO_RESIZE and cur_w > max_width:
                    ratio = max_width / cur_w
                    new_size = (max_width, max(1, int(cur_h * ratio)))
                    pil_img = pil_img.resize(new_size, Image.Resampling.LANCZOS)

                buf = BytesIO()
                pil_img.save(
                    buf,
                    format="JPEG",
                    quality=jpeg_quality,
                    optimize=True,
                )
                compressed_img_bytes = buf.getvalue()

                if len(compressed_img_bytes) < len(raw_bytes):
                    page.replace_image(xref, stream=compressed_img_bytes)
                    replaced_images += 1

        output_path.parent.mkdir(parents=True, exist_ok=True)
        doc.save(
            str(output_path),
            garbage=4,
            deflate=True,
            clean=True,
        )
    finally:
        doc.close()

    return output_path.stat().st_size, replaced_images


def compress_under_limit(input_path: Path, output_path: Path) -> dict[str, int | float | bool]:
    """Run progressive profiles until output is strictly under TARGET_MAX_BYTES."""
    original_bytes = input_path.stat().st_size
    final_bytes = original_bytes
    final_images = 0
    under_limit = False

    for max_w, quality in COMPRESSION_PROFILES:
        out_bytes, replaced_count = compress_single_pass(
            input_path=input_path,
            output_path=output_path,
            max_width=max_w,
            jpeg_quality=quality,
        )
        final_bytes = out_bytes
        final_images = replaced_count

        if final_bytes < TARGET_MAX_BYTES:
            under_limit = True
            break

    saved_bytes = original_bytes - final_bytes
    pct_saved = (saved_bytes / original_bytes * 100) if original_bytes > 0 else 0.0

    return {
        "original_bytes": original_bytes,
        "compressed_bytes": final_bytes,
        "saved_bytes": saved_bytes,
        "pct_saved": round(pct_saved, 2),
        "replaced_images": final_images,
        "under_limit": under_limit,
    }


class DownloadPdfHandler(FileSystemEventHandler):
    def __init__(self) -> None:
        super().__init__()
        self._recently_processed: set[Path] = set()

    def _handle_candidate(self, raw_path: str) -> None:
        path = Path(raw_path)

        if OUTPUT_DIR in path.parents or path.parent == OUTPUT_DIR:
            return

        if path.suffix.lower() != ".pdf":
            return

        if path in self._recently_processed:
            return

        if not wait_until_download_finishes(path):
            return

        file_size = path.stat().st_size
        if file_size <= TRIGGER_SIZE_BYTES:
            print(
                f"[SKIP] {path.name} ({file_size / (1024 * 1024):.2f} MB) is not over 14 MB."
            )
            return

        self._recently_processed.add(path)
        dest_file = OUTPUT_DIR / f"{path.stem}_compressed.pdf"

        print(
            f"[COMPRESSING] {path.name} ({file_size / (1024 * 1024):.2f} MB) -> target under 14 MB"
        )
        stats = compress_under_limit(path, dest_file)
        final_mb = stats["compressed_bytes"] / (1024 * 1024)

        if stats["under_limit"]:
            print(
                f"[SUCCESS - UNDER 14 MB] {dest_file.name}: {final_mb:.2f} MB "
                f"(saved {stats['pct_saved']}%, {stats['replaced_images']} images recompressed)."
            )
        else:
            print(
                f"[WARNING - STILL 14 MB OR MORE] {dest_file.name}: {final_mb:.2f} MB "
                f"(saved {stats['pct_saved']}%). Add a lower profile in COMPRESSION_PROFILES."
            )

    def on_created(self, event) -> None:
        if not event.is_directory:
            self._handle_candidate(event.src_path)

    def on_moved(self, event) -> None:
        if not event.is_directory:
            self._handle_candidate(event.dest_path)


def start_watcher() -> None:
    DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    handler = DownloadPdfHandler()
    observer = Observer()
    observer.schedule(handler, str(DOWNLOADS_DIR), recursive=False)
    observer.start()

    print(f"Watching {DOWNLOADS_DIR} for PDFs over 14 MB...")
    print(f"Saving compressed files (target under 14 MB) to {OUTPUT_DIR}")
    print("Press Ctrl + C to stop.\n")

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        observer.stop()
    observer.join()


if __name__ == "__main__":
    start_watcher()