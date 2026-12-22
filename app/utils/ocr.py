import errno
import os
import io
import logging
import platform
import shutil
import subprocess
import tempfile
import time
from PIL import Image

logger = logging.getLogger("nexacare.lab.ocr")

def get_ocr_engine():
    """Noop / legacy helper for backward compatibility."""
    return None


def sort_ocr_results(ocr_result) -> str:
    """
    Sorts PaddleOCR results to preserve horizontal line and table reading order.
    
    Supports both legacy list-based structure and new dictionary-based structure.
    """
    if not ocr_result:
        return ""
    
    blocks = []
    
    # 1. Handle dictionary-based structure (PaddleX / PaddleOCR 3.x)
    if isinstance(ocr_result[0], dict):
        page = ocr_result[0]
        texts = page.get("rec_texts", [])
        scores = page.get("rec_scores", [])
        polys = page.get("rec_polys", [])
        
        for poly, text, score in zip(polys, texts, scores):
            if hasattr(poly, "tolist"):
                poly_list = poly.tolist()
            else:
                poly_list = poly
            blocks.append([poly_list, (text, score)])
            
    # 2. Handle legacy list-of-lists structure
    elif isinstance(ocr_result[0], list):
        blocks = ocr_result[0]
        
    if not blocks:
        return ""
    
    # Sort blocks primarily by y-coordinate of top-left corner, secondarily by x-coordinate
    sorted_blocks = sorted(blocks, key=lambda b: (b[0][0][1], b[0][0][0]))
    
    lines = []
    current_line = []
    
    for block in sorted_blocks:
        box = block[0]
        text, conf = block[1]
        
        y = box[0][1]
        h = box[2][1] - box[0][1] # height of the bounding box
        
        if not current_line:
            current_line.append(block)
        else:
            prev_box = current_line[-1][0]
            prev_y = prev_box[0][1]
            prev_h = prev_box[2][1] - prev_box[0][1]
            
            # If the difference in y-coordinates is less than 50% of the box height,
            # we consider them to be on the same horizontal line.
            threshold = min(h, prev_h) * 0.5
            if abs(y - prev_y) < threshold:
                current_line.append(block)
            else:
                # Sort the current line by x-coordinate
                current_line.sort(key=lambda b: b[0][0][0])
                lines.append(current_line)
                current_line = [block]
                
    if current_line:
        current_line.sort(key=lambda b: b[0][0][0])
        lines.append(current_line)
        
    # Reassemble the text line by line
    line_texts = []
    for line in lines:
        line_texts.append(" ".join(b[1][0] for b in line))
        
    return "\n".join(line_texts)

def _resolve_tesseract_cmd() -> str:
    """Resolve the configured Tesseract executable path or default command."""
    from app.core.config import get_settings

    settings = get_settings()
    configured = (settings.TESSERACT_CMD or "").strip()
    if configured:
        return configured
    return "tesseract"


def _cleanup_temp_dir_with_retry(
    temp_dir: str,
    max_attempts: int = 5,
    base_delay: float = 0.05,
) -> None:
    """Remove a temporary OCR directory, retrying transient Windows file locks."""
    for attempt in range(max_attempts):
        try:
            shutil.rmtree(temp_dir)
            return
        except FileNotFoundError:
            return
        except OSError as exc:
            is_windows_lock = (
                isinstance(exc, PermissionError)
                or getattr(exc, "winerror", None) == 32
                or exc.errno in (errno.EACCES, errno.EBUSY)
            )
            if is_windows_lock and attempt < max_attempts - 1:
                time.sleep(base_delay * (2**attempt))
                continue
            logger.warning(
                "Could not remove temporary OCR directory %s after %d attempt(s): %s",
                temp_dir,
                attempt + 1,
                exc,
            )
            return


def extract_text_from_image_bytes(img_bytes: bytes) -> str:
    """Extract text from raw image bytes using Tesseract OCR in an isolated temp dir."""
    temp_dir = tempfile.mkdtemp(prefix="nexacare_ocr_")
    try:
        input_path = os.path.join(temp_dir, "input.png")
        with Image.open(io.BytesIO(img_bytes)) as img:
            if "A" in img.getbands():
                background = Image.new("RGB", img.size, (255, 255, 255))
                try:
                    background.paste(img, (0, 0), img.getchannel("A"))
                    background.save(input_path, format="PNG")
                finally:
                    background.close()
            else:
                img.save(input_path, format="PNG")

        tesseract_cmd = _resolve_tesseract_cmd()
        run_kwargs: dict = {
            "capture_output": True,
            "stdin": subprocess.DEVNULL,
            "check": False,
        }
        if platform.system() == "Windows" and hasattr(subprocess, "CREATE_NO_WINDOW"):
            run_kwargs["creationflags"] = subprocess.CREATE_NO_WINDOW

        try:
            proc = subprocess.run([tesseract_cmd, input_path, "stdout"], **run_kwargs)
        except FileNotFoundError as exc:
            raise RuntimeError(
                "tesseract is not installed or it's not in your PATH."
            ) from exc

        if proc.returncode != 0:
            stderr_text = (proc.stderr or b"").decode("utf-8", errors="replace").strip()
            raise RuntimeError(
                stderr_text or f"tesseract exited with status {proc.returncode}"
            )

        return (proc.stdout or b"").decode("utf-8", errors="replace")
    except Exception as e:
        logger.error(f"OCR extraction from image bytes failed: {e}")
        raise RuntimeError(f"OCR failed on image page: {e}") from e
    finally:
        _cleanup_temp_dir_with_retry(temp_dir)


def extract_text_from_pdf_bytes(pdf_bytes: bytes) -> str:
    """Extract text from PDF pages by rasterizing them to images and running OCR."""
    try:
        import fitz  # PyMuPDF
    except ImportError:
        logger.error("PyMuPDF (fitz) is not installed")
        raise RuntimeError("PyMuPDF is required to process PDF files for OCR")

    doc = None
    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
        if len(doc) == 0:
            raise ValueError("The uploaded PDF is empty")

        # 1. Try to extract native text if available (saves time by bypassing OCR)
        native_texts = []
        for page_num in range(len(doc)):
            page = doc.load_page(page_num)
            text = page.get_text().strip()
            if text:
                native_texts.append(text)

        combined_native_text = "\n\n".join(native_texts).strip()
        if len(combined_native_text) > 100:
            logger.info("Extracted digital text natively from PDF. Bypassing PaddleOCR.")
            return combined_native_text

        # 2. Fallback to image-based OCR if no native text is found
        logger.info("No native text found in PDF. Falling back to image-based PaddleOCR.")
        all_pages_text = []
        for page_num in range(len(doc)):
            page = doc.load_page(page_num)
            # Increase zoom for higher OCR accuracy (e.g. 2x zoom)
            zoom = 2.0
            mat = fitz.Matrix(zoom, zoom)
            pix = page.get_pixmap(matrix=mat)
            try:
                img_bytes = pix.tobytes("png")
            finally:
                pix = None
            page_text = extract_text_from_image_bytes(img_bytes)
            all_pages_text.append(f"--- Page {page_num + 1} ---\n{page_text}")

        return "\n\n".join(all_pages_text)
    except Exception as e:
        logger.error(f"OCR extraction from PDF bytes failed: {e}")
        raise RuntimeError(f"OCR failed on PDF document: {e}") from e
    finally:
        if doc is not None:
            doc.close()
