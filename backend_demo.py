from fastapi import FastAPI, File, UploadFile
from fastapi.responses import FileResponse
from fastapi.middleware.cors import CORSMiddleware
import uvicorn
import os
import uuid
import json
import signal
import shutil
from pathlib import Path
import time
import logging
import tempfile
from PIL import Image
import io
import threading
import re
from queue import Queue, Empty
from typing import Optional, Dict, Any, List

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[logging.StreamHandler()]
)

logger = logging.getLogger(__name__)

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

BASE_DIR = Path(__file__).parent
UPLOAD_DIR = BASE_DIR / "uploads"
OUTPUT_DIR = BASE_DIR / "outputs"
TEMP_DIR = BASE_DIR / "temp"
TASKS_FILE = BASE_DIR / "tasks.json"
UPLOAD_DIR.mkdir(exist_ok=True)
OUTPUT_DIR.mkdir(exist_ok=True)
TEMP_DIR.mkdir(exist_ok=True)

FILE_EXPIRE_HOURS = 24

tasks: Dict[str, Dict[str, Any]] = {}
task_lock = threading.Lock()
processing_lock = threading.Lock()

task_queue = Queue()
current_processing_task: Optional[str] = None
task_processor_thread: Optional[threading.Thread] = None
processor_running = True

MAX_FILENAME_LENGTH = 100


def extract_formula_number_mapping(native_pages: List[Dict[str, Any]]) -> Dict[str, str]:
    """
    从原生 JSON 数据中提取 display_formula 和 formula_number 的映射关系。
    返回格式: {display_formula 内容: formula_number 内容}
    """
    formula_mapping = {}
    
    for page_data in native_pages:
        if not page_data or 'parsing_res_list' not in page_data:
            continue
        
        parsing_list = page_data['parsing_res_list']
        
        for i, block in enumerate(parsing_list):
            block_label = block.get('block_label', '').lower()
            
            if block_label == 'display_formula':
                display_formula_content = block.get('block_content', '').strip()
                
                if i + 1 < len(parsing_list):
                    next_block = parsing_list[i + 1]
                    next_label = next_block.get('block_label', '').lower()
                    
                    if next_label == 'formula_number':
                        formula_number = next_block.get('block_content', '').strip()
                        if formula_number and display_formula_content:
                            formula_mapping[display_formula_content] = formula_number
    
    return formula_mapping


def normalize_formula_for_matching(formula: str) -> str:
    """
    规范化公式字符串，用于匹配比较。
    移除多余的空格和格式差异。
    """
    normalized = formula.strip()
    normalized = re.sub(r'\s+', ' ', normalized)
    normalized = re.sub(r'\s*\$\$\s*', '$$', normalized)
    normalized = re.sub(r'\s*\$\s*', '$', normalized)
    return normalized


def add_formula_numbers_to_markdown(
    markdown_content: str, 
    formula_mapping: Dict[str, str]
) -> str:
    """
    根据公式编号映射，在 markdown 内容的行外公式后添加编号。
    使用 \tag{编号} 格式添加编号。
    """
    if not formula_mapping:
        return markdown_content
    
    result_lines = []
    lines = markdown_content.split('\n')
    
    for line in lines:
        result_lines.append(line)
        
        if '$$' in line:
            for original_formula, formula_number in formula_mapping.items():
                normalized_original = normalize_formula_for_matching(original_formula)
                normalized_line = normalize_formula_for_matching(line)
                
                if normalized_original in normalized_line or original_formula in line:
                    if 'tag{' not in line.lower():
                        tag_number = formula_number.strip('() ')
                        if line.rstrip().endswith('$$'):
                            result_lines[-1] = line.rstrip()[:-2] + f'\\tag{{{tag_number}}}$$'
                        else:
                            result_lines[-1] = line.rstrip() + f'\\tag{{{tag_number}}}'
                    break
    
    return '\n'.join(result_lines)


def enhance_markdown_with_formula_numbers(output_dir: str):
    """
    读取 result.json 和 result.md，根据 JSON 中的 formula_number 信息
    增强 result.md 文件，给行外公式添加编号。
    """
    json_path = os.path.join(output_dir, "result.json")
    md_path = os.path.join(output_dir, "result.md")

    if not os.path.exists(json_path) or not os.path.exists(md_path):
        return

    try:
        with open(json_path, 'r', encoding='utf-8') as f:
            native_pages = json.load(f)

        formula_mapping = extract_formula_number_mapping(native_pages)

        if not formula_mapping:
            return

        with open(md_path, 'r', encoding='utf-8') as f:
            markdown_content = f.read()

        enhanced_content = add_formula_numbers_to_markdown(markdown_content, formula_mapping)

        with open(md_path, 'w', encoding='utf-8') as f:
            f.write(enhanced_content)

    except Exception as e:
        logger.error(f"[FORMULA] 增强 markdown 失败: {e}", exc_info=True)


def post_process_markdown(
    output_dir: str,
    remove_page_breaks: bool = True,
    convert_table_figure_refs: bool = True,
    enhance_formula_numbers: bool = True,
    convert_img_to_markdown: bool = True
):
    """
    对 result.md 进行后处理，包括：
    1. 删除页面分隔符 --- Page X ---
    2. 将表格和图的 div 转换为 Markdown 引用格式
    3. 为行外公式添加编号
    """
    md_path = os.path.join(output_dir, "result.md")

    if not os.path.exists(md_path):
        logger.warning(f"[POST-PROCESS] result.md 不存在，跳过后处理: {output_dir}")
        return

    try:
        with open(md_path, 'r', encoding='utf-8') as f:
            content = f.read()

        original_content = content

        if remove_page_breaks:
            content = re.sub(r'\n*--- Page \d+ ---\n*', '\n\n', content)
            content = re.sub(r'\n{3,}', '\n\n', content)

        if convert_table_figure_refs:
            protected_divs = []
            counter = 0

            def protect_img_div(match):
                nonlocal counter
                protected_div = f"__PROTECTED_DIV_{counter}__"
                protected_divs.append(match.group(0))
                counter += 1
                return protected_div

            content = re.sub(
                r'<div style="text-align: center;">\s*<img[^>]*>.*?</div>',
                protect_img_div,
                content,
                flags=re.DOTALL
            )

            content = re.sub(
                r'<div style="text-align: center;">(.*?)</div>',
                r'> \1',
                content,
                flags=re.DOTALL
            )

            for i, original in enumerate(protected_divs):
                content = content.replace(f"__PROTECTED_DIV_{i}__", original)

        if enhance_formula_numbers:
            json_path = os.path.join(output_dir, "result.json")
            if os.path.exists(json_path):
                with open(json_path, 'r', encoding='utf-8') as f:
                    native_pages = json.load(f)
                formula_mapping = extract_formula_number_mapping(native_pages)
                if formula_mapping:
                    content = add_formula_numbers_to_markdown(content, formula_mapping)

        if convert_img_to_markdown:
            def convert_img_to_md(match):
                img_tag = match.group(0)
                src_match = re.search(r'src=["\']([^"\']+)["\']', img_tag)
                src = src_match.group(1) if src_match else ''
                return f'![]({src})'

            content = re.sub(r'<div[^>]*>\s*<img[^>]*>.*?</div>', convert_img_to_md, content, flags=re.DOTALL)

            content = re.sub(r'<img([^>]*)>', convert_img_to_md, content)

        if content != original_content:
            with open(md_path, 'w', encoding='utf-8') as f:
                f.write(content)
            logger.info(f"[POST-PROCESS] ✅ 后处理完成 | 任务目录: {output_dir}")
        else:
            logger.info(f"[POST-PROCESS] 未做任何修改 | 任务目录: {output_dir}")

    except Exception as e:
        logger.error(f"[POST-PROCESS] ❌ 后处理失败: {e}", exc_info=True)

def sanitize_filename(filename: str) -> str:
    """
    清理文件名，移除或替换不合法字符，并截断过长名称。
    1. 移除或替换Windows/Windows/跨平台文件系统不允许的字符: < > : " / \\ | ? * 以及控制字符
    2. 替换连续空白字符为单个下划线
    3. 移除开头和结尾的空格、点、下划线
    4. 限制文件名长度（不含扩展名）到MAX_FILENAME_LENGTH
    """
    if not filename:
        return "untitled"

    name_without_ext = filename
    extension = ""

    last_dot = filename.rfind('.')
    if last_dot > 0:
        name_without_ext = filename[:last_dot]
        extension = filename[last_dot:]

    illegal_chars = '<>:"|?*\\/\r\n\t'

    for char in illegal_chars:
        name_without_ext = name_without_ext.replace(char, '_')

    name_without_ext = re.sub(r'[\x00-\x1f\x7f]', '', name_without_ext)

    name_without_ext = re.sub(r'[\s_]+', '_', name_without_ext)

    name_without_ext = name_without_ext.strip('._ ')

    if len(name_without_ext) > MAX_FILENAME_LENGTH:
        name_without_ext = name_without_ext[:MAX_FILENAME_LENGTH]

    name_without_ext = re.sub(r'_+$', '', name_without_ext)

    if not name_without_ext:
        name_without_ext = "untitled"

    sanitized = name_without_ext + extension

    logger.info(f"[FILENAME] 原始文件名: {filename} -> 清理后: {sanitized}")

    return sanitized

def save_tasks_to_disk():
    """Save tasks to disk for persistence across restarts."""
    try:
        with task_lock:
            tasks_data = {task_id: {
                k: v for k, v in task.items()
                if k not in ['file_path', 'result']
            } for task_id, task in tasks.items()}

        with open(TASKS_FILE, 'w', encoding='utf-8') as f:
            json.dump(tasks_data, f, ensure_ascii=False, indent=2)
        logger.info(f"Saved {len(tasks_data)} tasks to disk")
    except Exception as e:
        logger.error(f"Failed to save tasks to disk: {e}")

def load_tasks_from_disk():
    """Load tasks from disk if exists."""
    global tasks
    if not TASKS_FILE.exists():
        logger.info("No tasks file found, starting fresh")
        return

    try:
        with open(TASKS_FILE, 'r', encoding='utf-8') as f:
            tasks_data = json.load(f)

        for task_id, task_data in tasks_data.items():
            tasks[task_id] = task_data
            tasks[task_id]["file_path"] = None
            tasks[task_id]["result"] = None
            upload_files = list(UPLOAD_DIR.glob(f"{task_id}_*"))
            if upload_files:
                tasks[task_id]["file_path"] = str(upload_files[0])

        logger.info(f"Loaded {len(tasks)} tasks from disk")
    except Exception as e:
        logger.error(f"Failed to load tasks from disk: {e}")

def save_tasks_periodically():
    """Background thread to save tasks periodically."""
    while processor_running:
        try:
            time.sleep(30)
            save_tasks_to_disk()
        except Exception as e:
            logger.warning(f"Periodic save failed: {e}")

class PaddleOCRVLParser:
    def __init__(self):
        self.pipeline = None
        self._init_lock = threading.Lock()
        self._initialized = False
        self._init_error: Optional[str] = None

    def init(self):
        if self.pipeline is not None:
            return

        with self._init_lock:
            if self.pipeline is not None:
                return

            if self._init_error:
                raise RuntimeError(f"Previous initialization failed: {self._init_error}")

            try:
                logger.info("Initializing PaddleOCR-VL pipeline...")
                from paddleocr import PaddleOCRVL
                self.pipeline = PaddleOCRVL()
                self._initialized = True
                logger.info("PaddleOCR-VL pipeline initialized successfully")
            except Exception as e:
                self._init_error = str(e)
                logger.error(f"Failed to initialize PaddleOCR-VL: {e}")
                raise

    def reset(self):
        """Reset the parser state to handle new tasks properly."""
        with self._init_lock:
            self.pipeline = None
            self._initialized = False
            self._init_error = None
            logger.info("OCR parser reset for new task")

    def is_initialized(self) -> bool:
        return self.pipeline is not None

ocr_parser = PaddleOCRVLParser()

def cleanup_directory(dir_path: Path, max_age_hours: int = FILE_EXPIRE_HOURS, force_clean: bool = False):
    """Clean up old files in the specified directory."""
    if not dir_path.exists():
        return

    current_time = time.time()
    max_age_seconds = max_age_hours * 3600
    cleaned_count = 0
    dir_name = dir_path.name

    try:
        for item in dir_path.iterdir():
            try:
                if force_clean:
                    if item.is_file():
                        file_ext = item.suffix.lower()
                        item.unlink()
                        cleaned_count += 1
                        logger.info(f"[CLEANUP] 强制删除 {dir_name} 中的文件: {item.name}")
                    elif item.is_dir():
                        item.unlink()
                        cleaned_count += 1
                        logger.info(f"[CLEANUP] 强制删除 {dir_name} 中的目录: {item.name}")
                else:
                    item_age = current_time - item.stat().st_mtime
                    if item_age > max_age_seconds:
                        if item.is_file():
                            item.unlink()
                            cleaned_count += 1
                            logger.info(f"[CLEANUP] 删除过期 {dir_name} 文件: {item.name} (年龄: {item_age/3600:.1f}小时)")
                        elif item.is_dir():
                            shutil.rmtree(item)
                            cleaned_count += 1
                            logger.info(f"[CLEANUP] 删除过期 {dir_name} 目录: {item.name} (年龄: {item_age/3600:.1f}小时)")
            except Exception as e:
                logger.warning(f"[CLEANUP] 删除失败 {item}: {e}")
    except Exception as e:
        logger.warning(f"[CLEANUP] 扫描目录失败 {dir_path}: {e}")

    if cleaned_count > 0:
        logger.info(f"[CLEANUP] ✅ 已清理 {dir_name} 中的 {cleaned_count} 个过期项")

def cleanup_all(force: bool = False):
    """Clean up all temporary directories.

    Note: Only cleans UPLOAD_DIR and TEMP_DIR.
    OUTPUT_DIR is preserved to allow users to download previous results after server restart.
    """
    logger.info("[CLEANUP] ========== 开始清理临时文件 ==========")
    logger.info("[CLEANUP] 📂 清理上传目录 (PDF文件)...")
    cleanup_directory(UPLOAD_DIR, force_clean=force)
    logger.info("[CLEANUP] 📂 清理临时目录 (临时文件)...")
    cleanup_directory(TEMP_DIR, force_clean=force)
    logger.info("[CLEANUP] ✅ 清理完成 - 保留outputs目录以便用户下载之前的解析结果")

def cleanup_task_files(task_id: str):
    """Clean up files for a specific task (except outputs for download)."""
    try:
        temp_task_dir = TEMP_DIR / task_id
        if temp_task_dir.exists():
            try:
                shutil.rmtree(temp_task_dir)
                logger.info(f"Deleted temp directory: {temp_task_dir}")
            except Exception as e:
                logger.warning(f"Failed to delete {temp_task_dir}: {e}")
    except Exception as e:
        logger.warning(f"Failed to cleanup task {task_id}: {e}")

def cleanup_task_all_files(task_id: str):
    """Clean up all files for a specific task including uploads and outputs."""
    try:
        for file_path in UPLOAD_DIR.glob(f"{task_id}_*"):
            try:
                file_path.unlink()
                logger.info(f"Deleted upload file: {file_path}")
            except Exception as e:
                logger.warning(f"Failed to delete {file_path}: {e}")

        output_task_dir = OUTPUT_DIR / task_id
        if output_task_dir.exists():
            try:
                shutil.rmtree(output_task_dir)
                logger.info(f"Deleted output directory: {output_task_dir}")
            except Exception as e:
                logger.warning(f"Failed to delete {output_task_dir}: {e}")

        temp_task_dir = TEMP_DIR / task_id
        if temp_task_dir.exists():
            try:
                shutil.rmtree(temp_task_dir)
                logger.info(f"Deleted temp directory: {temp_task_dir}")
            except Exception as e:
                logger.warning(f"Failed to delete {temp_task_dir}: {e}")
    except Exception as e:
        logger.warning(f"Failed to cleanup task {task_id}: {e}")

def start_cleanup_scheduler():
    """Start a background thread to periodically clean up expired files."""
    def run_cleanup():
        while processor_running:
            try:
                time.sleep(3600)
                cleanup_all()
            except Exception as e:
                logger.warning(f"Scheduled cleanup failed: {e}")

    cleanup_thread = threading.Thread(target=run_cleanup, daemon=True)
    cleanup_thread.start()
    logger.info("Cleanup scheduler started")

def signal_handler(signum, frame):
    """Handle shutdown signals gracefully."""
    global processor_running
    logger.info(f"Received signal {signum}, shutting down gracefully...")
    processor_running = False
    save_tasks_to_disk()
    cleanup_all(force=True)
    logger.info("Server shutdown complete")
    exit(0)

def convert_pdf_to_images(pdf_path: str, output_dir: Path):
    """Convert PDF to images and return page info."""
    try:
        from pdf2image import convert_from_path
    except ImportError:
        raise ImportError("pdf2image is required for PDF processing. Install with: pip install pdf2image")

    images_info = []
    images = convert_from_path(pdf_path, dpi=150)

    for i, image in enumerate(images):
        page_num = i + 1
        image_filename = f"page_{page_num}.png"
        image_path = output_dir / image_filename
        image.save(image_path, "PNG")

        images_info.append({
            "page": page_num,
            "image_path": str(image_path),
            "width": image.width,
            "height": image.height
        })
        logger.info(f"Converted page {page_num}: {image.width}x{image.height}")

    return images_info

def convert_pdf_page_to_image(pdf_path: str, page_num: int, output_dir: Path):
    """Convert a specific PDF page to image."""
    try:
        from pdf2image import convert_from_path
    except ImportError:
        raise ImportError("pdf2image is required for PDF processing. Install with: pip install pdf2image")

    images = convert_from_path(pdf_path, dpi=150, first_page=page_num, last_page=page_num)
    if not images:
        return None

    image = images[0]
    image_filename = f"page_{page_num}.png"
    image_path = output_dir / image_filename
    image.save(image_path, "PNG")

    return {
        "page": page_num,
        "image_path": str(image_path),
        "width": image.width,
        "height": image.height
    }

def get_pdf_page_count(file_path: str) -> int:
    """Get the number of pages in a PDF file."""
    try:
        from pdf2image import pdfinfo_from_path
        info = pdfinfo_from_path(file_path)
        return info.get('Pages', 0)
    except Exception as e:
        logger.warning(f"Could not get PDF page count: {e}")
        return 1

TASK_TIMEOUT_SECONDS = 300

def process_document(file_path: str, output_dir: str, task_id: str) -> Dict[str, Any]:
    """Process document parsing with proper error handling and timeout."""
    global current_processing_task

    current_time = time.strftime("%Y-%m-%d %H:%M:%S")

    with task_lock:
        filename = tasks.get(task_id, {}).get("filename", "unknown")

    logger.info(f"[{current_time}] [OCR] 🔧 正在初始化OCR解析器 | 文件: {filename} | 任务ID: {task_id}")
    ocr_parser.reset()
    ocr_parser.init()
    logger.info(f"[{current_time}] [OCR] ✅ OCR解析器初始化完成 | 文件: {filename} | 任务ID: {task_id}")

    file_ext = os.path.splitext(file_path)[1].lower()
    is_pdf = file_ext == '.pdf'

    logger.info(f"[{current_time}] [OCR] 📄 开始解析文档 | 文件: {filename} | 任务ID: {task_id} | 类型: {'PDF' if is_pdf else '图片'}")

    try:
        if is_pdf:
            result = _parse_pdf(file_path, output_dir, task_id)
        else:
            result = _parse_image(file_path, output_dir, task_id)

        current_time = time.strftime("%Y-%m-%d %H:%M:%S")
        logger.info(f"[{current_time}] [OCR] 🎉 文档解析成功完成 | 文件: {filename} | 任务ID: {task_id} | 提取块数: {len(result.get('blocks', []))}")
        return result

    except Exception as e:
        current_time = time.strftime("%Y-%m-%d %H:%M:%S")
        logger.error(f"[{current_time}] [OCR] ❌ 文档解析失败 | 文件: {filename} | 任务ID: {task_id} | 错误: {str(e)}", exc_info=True)
        raise

def _match_image_to_block(image_filename: str, bbox: list) -> bool:
    """检查图片文件名中的 bbox 是否与 block bbox 匹配（考虑一定容差）"""
    if not image_filename.startswith('img_in_'):
        return False
    
    try:
        parts = image_filename.replace('.jpg', '').replace('.png', '').split('_')
        if len(parts) < 6:
            return False
        
        img_bbox = [int(parts[2]), int(parts[3]), int(parts[4]), int(parts[5])]
        
        tolerance = 5
        return (abs(img_bbox[0] - bbox[0]) <= tolerance and 
                abs(img_bbox[1] - bbox[1]) <= tolerance and 
                abs(img_bbox[2] - bbox[2]) <= tolerance and 
                abs(img_bbox[3] - bbox[3]) <= tolerance)
    except:
        return False

def populate_image_blocks(output_dir: str, native_pages: list):
    """扫描 imgs 目录，填充图片 block 的 content"""
    imgs_dir = Path(output_dir) / "imgs"
    if not imgs_dir.exists():
        return
    
    image_files = list(imgs_dir.glob("*.jpg")) + list(imgs_dir.glob("*.png"))
    
    for page_data in native_pages:
        if not page_data or 'parsing_res_list' not in page_data:
            continue
        
        page_width = page_data.get('width', 0)
        page_height = page_data.get('height', 0)
        
        for block in page_data['parsing_res_list']:
            block_label = block.get('block_label', '').lower()
            
            if block_label in ['image', 'chart', 'figure']:
                block_bbox = block.get('block_bbox', [])
                block_content = block.get('block_content', '')
                
                if not block_content or block_content.strip() == '':
                    for img_file in image_files:
                        img_bbox = _extract_bbox_from_filename(img_file.name)
                        if img_bbox and _bboxes_match(block_bbox, img_bbox):
                            img_tag = f'<img src="imgs/{img_file.name}" alt="Image" style="max-width: 100%; height: auto;" />'
                            block['block_content'] = img_tag
                            logger.info(f"[IMAGE] 已填充图片: {img_file.name} -> block {block.get('block_id', '?')}")
                            break

def _extract_bbox_from_filename(filename: str) -> list:
    """从文件名中提取 bbox
    文件名格式: img_in_{label}_box_{x1}_{y1}_{x2}_{y2}.jpg
    例如: img_in_chart_box_664_481_1136_838.jpg
    """
    try:
        if not filename.startswith('img_in_'):
            return None

        parts = filename.replace('.jpg', '').replace('.png', '').split('_')
        # img, in, {label}, box, {x1}, {y1}, {x2}, {y2}
        if len(parts) >= 8:
            return [int(parts[4]), int(parts[5]), int(parts[6]), int(parts[7])]
    except:
        pass
    return None

def _bboxes_match(bbox1: list, bbox2: list, tolerance: int = 5) -> bool:
    """比较两个 bbox 是否匹配（考虑容差）"""
    if len(bbox1) < 4 or len(bbox2) < 4:
        return False
    
    return (abs(bbox1[0] - bbox2[0]) <= tolerance and 
            abs(bbox1[1] - bbox2[1]) <= tolerance and 
            abs(bbox1[2] - bbox2[2]) <= tolerance and 
            abs(bbox1[3] - bbox2[3]) <= tolerance)

def _parse_pdf(pdf_path: str, output_dir: str, task_id: str):
    """Parse PDF document by converting each page to image."""
    current_time = time.strftime("%Y-%m-%d %H:%M:%S")

    with task_lock:
        filename = tasks.get(task_id, {}).get("filename", "unknown")

    logger.info(f"[{current_time}] [PDF] 📁 创建临时目录 | 任务ID: {task_id}")
    temp_pdf_dir = TEMP_DIR / task_id
    temp_pdf_dir.mkdir(exist_ok=True)

    logger.info(f"[{current_time}] [PDF] 🔍 获取PDF页数 | 任务ID: {task_id}")
    page_count = get_pdf_page_count(pdf_path)
    logger.info(f"[{current_time}] [PDF] 📑 PDF总页数: {page_count} | 任务ID: {task_id}")

    markdown_pages = []
    successful_pages = 0

    for page_num in range(1, page_count + 1):
        current_time = time.strftime("%Y-%m-%d %H:%M:%S")

        with task_lock:
            if tasks.get(task_id, {}).get("status") == "cancelled":
                logger.info(f"[{current_time}] [PDF] ⚠️ 任务在第 {page_num} 页时被取消 | 任务ID: {task_id}")
                raise Exception("Task was cancelled")

            tasks[task_id]["progress"] = {
                "current_page": page_num,
                "total_pages": page_count,
                "stage": "converting",
                "message": f"正在转换第 {page_num}/{page_count} 页为图片..."
            }

        logger.info(f"[{current_time}] [PDF] 📄 正在处理第 {page_num}/{page_count} 页 | 任务ID: {task_id}")

        try:
            logger.info(f"[{current_time}] [PDF] 🖼️ 正在转换第 {page_num} 页为图片 | 任务ID: {task_id}")
            page_info = convert_pdf_page_to_image(pdf_path, page_num, temp_pdf_dir)
            if not page_info:
                logger.warning(f"[{current_time}] [PDF] ⚠️ 第 {page_num} 页转换失败 | 任务ID: {task_id}")
                continue
            logger.info(f"[{current_time}] [PDF] ✅ 第 {page_num} 页转换成功 ({page_info['width']}x{page_info['height']}) | 任务ID: {task_id}")
        except Exception as e:
            logger.error(f"[{current_time}] [PDF] ❌ 第 {page_num} 页转换错误: {e} | 任务ID: {task_id}")
            continue

        try:
            with task_lock:
                tasks[task_id]["progress"] = {
                    "current_page": page_num,
                    "total_pages": page_count,
                    "stage": "ocr",
                    "message": f"正在OCR识别第 {page_num}/{page_count} 页..."
                }

            logger.info(f"[{current_time}] [OCR] 🔍 正在OCR识别第 {page_num} 页 | 任务ID: {task_id}")
            output = ocr_parser.pipeline.predict(page_info["image_path"])
            logger.info(f"[{current_time}] [OCR] ✅ 第 {page_num} 页OCR识别完成 | 任务ID: {task_id}")
        except Exception as e:
            logger.error(f"[{current_time}] [OCR] ❌ 第 {page_num} 页OCR处理错误: {e} | 任务ID: {task_id}")
            continue

        page_markdown = ""
        page_width = page_info["width"]
        page_height = page_info["height"]

        for result in output:
            try:
                result.save_to_markdown(save_path=output_dir)
                result.save_to_json(save_path=output_dir)
                logger.info(f"[{current_time}] [IO] 💾 第 {page_num} 页结果已保存 | 任务ID: {task_id}")
            except Exception as e:
                logger.warning(f"[{current_time}] [IO] ⚠️ 第 {page_num} 页保存失败: {e} | 任务ID: {task_id}")

            try:
                page_markdown += _extract_markdown_from_result(result)
            except Exception as e:
                logger.warning(f"[{current_time}] [EXTRACT] ⚠️ 第 {page_num} 页markdown提取失败: {e} | 任务ID: {task_id}")

        markdown_pages.append(f"--- Page {page_num} ---\n\n{page_markdown}")
        successful_pages += 1

        with task_lock:
            tasks[task_id]["progress"] = {
                "current_page": page_num,
                "total_pages": page_count,
                "stage": "completed",
                "message": f"第 {page_num}/{page_count} 页处理完成"
            }

        current_time = time.strftime("%Y-%m-%d %H:%M:%S")
        logger.info(f"[{current_time}] [PROGRESS] ✅ 第 {page_num}/{page_count} 页处理完成 | 成功: {successful_pages} 页 | 任务ID: {task_id}")

    if not markdown_pages:
        current_time = time.strftime("%Y-%m-%d %H:%M:%S")
        logger.error(f"[{current_time}] [PDF] ❌ 所有页面解析失败 | 任务ID: {task_id}")
        raise Exception("No pages were successfully parsed")

    current_time = time.strftime("%Y-%m-%d %H:%M:%S")
    logger.info(f"[{current_time}] [IO] 💾 正在写入输出文件 ({successful_pages}/{page_count} 页成功) | 任务ID: {task_id}")

    markdown_content = "\n\n".join(markdown_pages)

    md_path = os.path.join(output_dir, "result.md")
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(markdown_content)
    md_size = os.path.getsize(md_path) / 1024
    logger.info(f"[{current_time}] [IO] ✅ Markdown文件已保存: {md_path} | 大小: {md_size:.2f} KB | 任务ID: {task_id}")

    native_pages = []
    page_files = sorted(
        [f for f in os.listdir(output_dir) if f.startswith('page_') and f.endswith('_res.json')],
        key=lambda x: int(x.replace('page_', '').replace('_res.json', ''))
    )
    for page_file in page_files:
        page_file_path = os.path.join(output_dir, page_file)
        try:
            with open(page_file_path, 'r', encoding='utf-8') as f:
                page_data = json.load(f)
                native_pages.append(page_data)
        except Exception as e:
            logger.warning(f"[{current_time}] [IO] ⚠️ 读取原生JSON失败: {page_file} | 错误: {e} | 任务ID: {task_id}")

    json_content = native_pages

    current_time = time.strftime("%Y-%m-%d %H:%M:%S")
    logger.info(f"[{current_time}] [IMAGE] 开始扫描并填充图片 blocks | 任务ID: {task_id}")
    populate_image_blocks(output_dir, native_pages)
    json_content = native_pages

    json_path = os.path.join(output_dir, "result.json")
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(json_content, f, ensure_ascii=False, indent=2)
    json_size = os.path.getsize(json_path) / 1024
    logger.info(f"[{current_time}] [IO] ✅ JSON文件已保存: {json_path} | 大小: {json_size:.2f} KB | 页数: {len(native_pages)} | 任务ID: {task_id}")

    blocks_for_frontend = []
    for page_idx, page_data in enumerate(native_pages):
        if page_data:
            parsing_res = page_data.get('parsing_res_list', [])
            page_width = page_data.get('width', 0)
            page_height = page_data.get('height', 0)
            actual_page_num = page_idx + 1
            for idx, item in enumerate(parsing_res):
                block_label = item.get('block_label', 'text').lower()
                content = item.get('block_content', '')
                bbox = item.get('block_bbox', [0, 0, page_width, page_height])
                polygon_points = item.get('block_polygon_points', [])
                block_id = item.get('block_id', len(blocks_for_frontend))
                block_order = item.get('block_order')
                if content and block_label not in ['header', 'footer', 'header_image', 'footer_image', 'aside_text', 'number', 'footnote']:
                    blocks_for_frontend.append({
                        "id": len(blocks_for_frontend),
                        "native_id": block_id,
                        "type": block_label,
                        "content": content[:500] if len(str(content)) > 500 else str(content),
                        "full_content": str(content),
                        "bbox": [int(x) for x in bbox] if isinstance(bbox, list) else [0, 0, page_width, page_height],
                        "polygon_points": polygon_points,
                        "label": block_label.capitalize(),
                        "block_order": block_order,
                        "page": actual_page_num,
                        "pdfWidth": page_width,
                        "pdfHeight": page_height
                    })

    result_data = {
        "markdown": f"http://localhost:8000/api/download/{task_id}/markdown",
        "json": f"http://localhost:8000/api/download/{task_id}/json",
        "demo_markdown": markdown_content,
        "blocks": blocks_for_frontend,
        "native_pages": native_pages
    }

    current_time = time.strftime("%Y-%m-%d %H:%M:%S")
    logger.info(f"[{current_time}] [RESULT] 📊 返回结果数据 | 总块数: {len(blocks_for_frontend)} | 原生页数: {len(native_pages)} | 任务ID: {task_id}")
    return result_data

def _parse_image(image_path: str, output_dir: str, task_id: str):
    """Parse a single image file."""
    current_time = time.strftime("%Y-%m-%d %H:%M:%S")

    with task_lock:
        filename = tasks.get(task_id, {}).get("filename", "unknown")

    logger.info(f"[{current_time}] [OCR] 🔍 正在对图片进行OCR识别 | 文件: {filename} | 任务ID: {task_id}")
    output = ocr_parser.pipeline.predict(image_path)
    logger.info(f"[{current_time}] [OCR] ✅ 图片OCR识别完成 | 文件: {filename} | 任务ID: {task_id}")

    markdown_content = ""

    img = Image.open(image_path)
    img_width, img_height = img.size

    for result in output:
        result.save_to_markdown(save_path=output_dir)
        result.save_to_json(save_path=output_dir)
        markdown_content += _extract_markdown_from_result(result)

    native_pages = []
    page_files = sorted(
        [f for f in os.listdir(output_dir) if f.startswith('page_') and f.endswith('_res.json')],
        key=lambda x: int(x.replace('page_', '').replace('_res.json', ''))
    )
    for page_file in page_files:
        page_file_path = os.path.join(output_dir, page_file)
        try:
            with open(page_file_path, 'r', encoding='utf-8') as f:
                page_data = json.load(f)
                native_pages.append(page_data)
        except Exception as e:
            logger.warning(f"[{current_time}] [IO] ⚠️ 读取原生JSON失败: {page_file} | 错误: {e} | 任务ID: {task_id}")

    json_content = native_pages

    current_time = time.strftime("%Y-%m-%d %H:%M:%S")
    logger.info(f"[{current_time}] [IMAGE] 开始扫描并填充图片 blocks | 任务ID: {task_id}")
    populate_image_blocks(output_dir, native_pages)
    json_content = native_pages

    md_path = os.path.join(output_dir, "result.md")
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(markdown_content)

    json_path = os.path.join(output_dir, "result.json")
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(json_content, f, ensure_ascii=False, indent=2)

    blocks_for_frontend = []
    for page_idx, page_data in enumerate(native_pages):
        if page_data:
            parsing_res = page_data.get('parsing_res_list', [])
            page_width = page_data.get('width', img_width)
            page_height = page_data.get('height', img_height)
            actual_page_num = page_idx + 1
            for idx, item in enumerate(parsing_res):
                block_label = item.get('block_label', 'text').lower()
                content = item.get('block_content', '')
                bbox = item.get('block_bbox', [0, 0, page_width, page_height])
                polygon_points = item.get('block_polygon_points', [])
                block_id = item.get('block_id', len(blocks_for_frontend))
                block_order = item.get('block_order')
                if content and block_label not in ['header', 'footer', 'header_image', 'footer_image', 'aside_text', 'number', 'footnote']:
                    blocks_for_frontend.append({
                        "id": len(blocks_for_frontend),
                        "native_id": block_id,
                        "type": block_label,
                        "content": content[:500] if len(str(content)) > 500 else str(content),
                        "full_content": str(content),
                        "bbox": [int(x) for x in bbox] if isinstance(bbox, list) else [0, 0, page_width, page_height],
                        "polygon_points": polygon_points,
                        "label": block_label.capitalize(),
                        "block_order": block_order,
                        "page": actual_page_num,
                        "pdfWidth": page_width,
                        "pdfHeight": page_height
                    })

    logger.info(f"[{current_time}] [IO] ✅ 图片解析完成 | Markdown: {md_path} | JSON: {json_path} | 任务ID: {task_id}")

    return {
        "markdown": f"http://localhost:8000/api/download/{task_id}/markdown",
        "json": f"http://localhost:8000/api/download/{task_id}/json",
        "demo_markdown": markdown_content,
        "blocks": blocks_for_frontend,
        "native_pages": native_pages
    }

def _extract_markdown_from_result(result) -> str:
    """Extract markdown content from result object."""
    try:
        result.print()
        temp_dir = tempfile.mkdtemp()
        result.save_to_markdown(save_path=temp_dir)

        for f in os.listdir(temp_dir):
            if f.endswith('.md'):
                full_path = os.path.join(temp_dir, f)
                with open(full_path, 'r', encoding='utf-8') as f:
                    content = f.read()
                shutil.rmtree(temp_dir)
                return content

        shutil.rmtree(temp_dir)
    except Exception as e:
        logger.warning(f"Failed to extract markdown: {e}")
    return ""

def task_processor():
    """Background thread that processes tasks from the queue."""
    global current_processing_task, processor_running

    logger.info("Task processor thread started")

    while processor_running:
        task_id = None
        try:
            task_id = task_queue.get(timeout=1.0)
            logger.info(f"[TASK {task_id}] Retrieved from queue")

            with processing_lock:
                current_processing_task = task_id

            try:
                task = tasks.get(task_id)
                if not task:
                    logger.error(f"Task {task_id} not found in tasks dict")
                    task_queue.task_done()
                    continue

                if task.get("status") == "cancelled":
                    logger.info(f"Task {task_id} was cancelled before processing")
                    task_queue.task_done()
                    continue

                file_path = task.get("file_path")
                if not file_path or not os.path.exists(file_path):
                    logger.error(f"Task {task_id} has no file path or file not found")
                    with task_lock:
                        tasks[task_id]["status"] = "failed"
                        tasks[task_id]["message"] = "文件不存在或路径错误"
                    save_tasks_to_disk()
                    task_queue.task_done()
                    continue

                with task_lock:
                    tasks[task_id]["processing"] = True
                    tasks[task_id]["start_time"] = time.time()
                    tasks[task_id]["status"] = "processing"
                    filename = tasks[task_id].get("filename", "unknown")
                    is_pdf = filename.lower().endswith('.pdf') if filename else False

                    if is_pdf:
                        try:
                            page_count = get_pdf_page_count(file_path)
                        except:
                            page_count = 1
                        tasks[task_id]["progress"] = {
                            "current_page": 0,
                            "total_pages": page_count,
                            "stage": "initializing",
                            "message": "正在初始化解析器..."
                        }
                    else:
                        tasks[task_id]["progress"] = {
                            "current_page": 0,
                            "total_pages": 1,
                            "stage": "initializing",
                            "message": "正在初始化解析器..."
                        }

                current_time = time.strftime("%Y-%m-%d %H:%M:%S")
                output_dir = str(OUTPUT_DIR / task_id)
                os.makedirs(output_dir, exist_ok=True)

                logger.info(f"[{current_time}] [PARSE] 🔄 解析任务开始执行 | 文件: {filename} | 任务ID: {task_id}")
                result_data = process_document(file_path, output_dir, task_id)

                current_time = time.strftime("%Y-%m-%d %H:%M:%S")
                logger.info(f"[{current_time}] [PARSE] ✅ 文档解析完成 | 文件: {filename} | 任务ID: {task_id}")

                with task_lock:
                    post_options = tasks.get(task_id, {}).get("post_options", {})

                if post_options:
                    current_time = time.strftime("%Y-%m-%d %H:%M:%S")
                    logger.info(f"[{current_time}] [POST-PROCESS] 🚀 开始后处理 | 任务ID: {task_id}")
                    post_process_markdown(
                        output_dir,
                        remove_page_breaks=post_options.get("remove_page_breaks", True),
                        convert_table_figure_refs=post_options.get("convert_table_figure_refs", True),
                        enhance_formula_numbers=post_options.get("enhance_formula_numbers", True),
                        convert_img_to_markdown=post_options.get("convert_img_to_markdown", False)
                    )

                with task_lock:
                    if tasks.get(task_id, {}).get("status") != "cancelled":
                        tasks[task_id]["status"] = "completed"
                        tasks[task_id]["result"] = result_data
                        tasks[task_id]["processing"] = False
                        tasks[task_id]["completed_time"] = time.time()
                        logger.info(f"[{current_time}] [PARSE] 📊 状态已更新为已完成 | 文件: {filename} | 任务ID: {task_id}")
                    else:
                        tasks[task_id]["processing"] = False
                        logger.info(f"[{current_time}] [PARSE] ⚠️ 任务在处理过程中被取消 | 文件: {filename} | 任务ID: {task_id}")

                save_tasks_to_disk()
                cleanup_task_files(task_id)
                task_queue.task_done()
                logger.info(f"[{current_time}] [PARSE] 🏁 任务处理完成 | 文件: {filename} | 任务ID: {task_id}")

            except Exception as e:
                logger.error(f"[TASK {task_id}] Error during processing: {str(e)}", exc_info=True)
                try:
                    with task_lock:
                        if tasks.get(task_id, {}).get("status") != "cancelled":
                            tasks[task_id]["status"] = "failed"
                            tasks[task_id]["message"] = f"处理失败: {str(e)}"
                            tasks[task_id]["processing"] = False
                            logger.info(f"[TASK {task_id}] Status updated to failed, processing set to False")
                    save_tasks_to_disk()
                    cleanup_task_files(task_id)
                except:
                    pass
                task_queue.task_done()
                logger.info(f"[TASK {task_id}] Task done signal sent (after error)")

            finally:
                with processing_lock:
                    current_processing_task = None

        except Empty:
            continue
        except Exception as e:
            logger.error(f"Task processor critical error: {e}", exc_info=True)
            if task_id:
                try:
                    task_queue.task_done()
                except:
                    pass
            time.sleep(0.1)

    logger.info("Task processor thread stopped")

def start_task_processor():
    """Start the background task processor thread."""
    global task_processor_thread, processor_running

    if task_processor_thread and task_processor_thread.is_alive():
        return

    processor_running = True
    task_processor_thread = threading.Thread(target=task_processor, daemon=True)
    task_processor_thread.start()
    logger.info("Task processor thread started")

@app.post("/api/upload")
async def upload_file(file: UploadFile = File(...)):
    task_id = str(uuid.uuid4())
    current_time = time.strftime("%Y-%m-%d %H:%M:%S")

    original_filename = file.filename
    sanitized_filename = sanitize_filename(original_filename)
    file_path = UPLOAD_DIR / f"{task_id}_{sanitized_filename}"

    logger.info(f"[{current_time}] [UPLOAD] 正在接收文件: {original_filename} (大小: 等待写入)")

    with open(file_path, "wb") as buffer:
        content = await file.read()
        buffer.write(content)

    file_size = os.path.getsize(file_path)
    file_size_mb = file_size / (1024 * 1024)

    with task_lock:
        tasks[task_id] = {
            "status": "uploaded",
            "message": "文件已上传，点击开始解析",
            "file_path": str(file_path),
            "filename": sanitized_filename,
            "original_filename": original_filename,
            "start_time": time.time(),
            "processing": False,
            "upload_time": time.time(),
            "result": None,
            "file_size": file_size
        }

    logger.info(f"[{current_time}] [UPLOAD] ✅ 文件传输完成: {sanitized_filename} | 原始: {original_filename} | 大小: {file_size_mb:.2f} MB | 任务ID: {task_id}")

    return {"task_id": task_id, "filename": sanitized_filename, "original_filename": original_filename, "status": "uploaded"}

    save_tasks_to_disk()

    return {"task_id": task_id, "filename": file.filename, "status": "uploaded"}

@app.post("/api/parse/{task_id}")
async def start_parse(task_id: str, request: Optional[Dict[str, Any]] = None):
    """Start parsing a specific task."""
    current_time = time.strftime("%Y-%m-%d %H:%M:%S")

    post_options = {}
    if request and "post_options" in request:
        post_options = request["post_options"]

    with task_lock:
        if task_id not in tasks:
            return {"status": "error", "message": "任务不存在"}

        task = tasks[task_id]

        if task["status"] == "completed":
            return {"status": "error", "message": "任务已完成"}

        if task["status"] == "processing":
            return {"status": "error", "message": "任务正在处理中"}

        if task["status"] == "failed":
            return {"status": "error", "message": "任务已失败"}

        task["status"] = "pending"
        task["message"] = "已加入队列，等待处理"
        task["post_options"] = post_options

        filename = task.get("filename", "")

    task_queue.put(task_id)
    logger.info(f"[{current_time}] [PARSE] ⏳ 解析任务已开始: {filename} | 任务ID: {task_id} | 后处理选项: {post_options}")

    save_tasks_to_disk()

    return {"status": "ok", "message": "已开始解析"}

@app.get("/api/tasks")
async def get_all_tasks():
    """Get all tasks for displaying in sidebar."""
    with task_lock:
        task_list = []
        for task_id, task in sorted(tasks.items(), key=lambda x: x[1].get('upload_time', 0), reverse=True):
            task_info = {
                "task_id": task_id,
                "filename": task.get("filename", ""),
                "status": task.get("status", "unknown"),
                "message": task.get("message", ""),
                "upload_time": task.get("upload_time", 0),
                "processing": task.get("processing", False)
            }

            if task.get("status") == "completed":
                result = task.get("result")
                if result:
                    task_info["has_result"] = True
                    task_info["demo_markdown"] = result.get("demo_markdown", "")[:200]
                else:
                    output_task_dir = OUTPUT_DIR / task_id
                    result_json_path = output_task_dir / "result.json"
                    if result_json_path.exists():
                        task_info["has_result"] = True
                        task_info["demo_markdown"] = ""
                    else:
                        task_info["has_result"] = False
            else:
                task_info["has_result"] = False

            task_list.append(task_info)

    return {"tasks": task_list}

@app.get("/api/status/{task_id}")
async def get_status(task_id: str):
    logger.info(f"[DEBUG] Checking status for task: {task_id}")

    with task_lock:
        if task_id not in tasks:
            logger.info(f"[DEBUG] Task not found: {task_id}")
            return {"status": "error", "message": "任务不存在"}

        task = tasks[task_id]
        current_status = task["status"]
        is_processing = task.get("processing", False)
        logger.info(f"[DEBUG] Task {task_id} - status: {current_status}, processing: {is_processing}")

        if current_status == "completed":
            result = task.get("result", {})

            if not result:
                logger.warning(f"[DEBUG] Task {task_id} completed but no result in memory, attempting to reload from disk")
                output_task_dir = OUTPUT_DIR / task_id
                result_json_path = output_task_dir / "result.json"
                result_md_path = output_task_dir / "result.md"

                if result_json_path.exists():
                    try:
                        with open(result_json_path, 'r', encoding='utf-8') as f:
                            native_pages = json.load(f)

                        logger.info(f"[DEBUG] Task {task_id} 从磁盘重新加载后，填充图片 blocks")
                        populate_image_blocks(str(output_task_dir), native_pages)

                        blocks_for_frontend = []
                        for page_idx, page_data in enumerate(native_pages):
                            if page_data:
                                parsing_res = page_data.get('parsing_res_list', [])
                                page_width = page_data.get('width', 0)
                                page_height = page_data.get('height', 0)
                                actual_page_num = page_idx + 1
                                for idx, item in enumerate(parsing_res):
                                    block_label = item.get('block_label', 'text').lower()
                                    content = item.get('block_content', '')
                                    bbox = item.get('block_bbox', [0, 0, page_width, page_height])
                                    polygon_points = item.get('block_polygon_points', [])
                                    block_id = item.get('block_id', len(blocks_for_frontend))
                                    block_order = item.get('block_order')
                                    if content and block_label not in ['header', 'footer', 'header_image', 'footer_image', 'aside_text', 'number', 'footnote']:
                                        blocks_for_frontend.append({
                                            "id": len(blocks_for_frontend),
                                            "native_id": block_id,
                                            "type": block_label,
                                            "content": content[:500] if len(str(content)) > 500 else str(content),
                                            "full_content": str(content),
                                            "bbox": [int(x) for x in bbox] if isinstance(bbox, list) else [0, 0, page_width, page_height],
                                            "polygon_points": polygon_points,
                                            "label": block_label.capitalize(),
                                            "block_order": block_order,
                                            "page": actual_page_num,
                                            "pdfWidth": page_width,
                                            "pdfHeight": page_height
                                        })

                        demo_markdown = ""
                        if result_md_path.exists():
                            with open(result_md_path, 'r', encoding='utf-8') as f:
                                demo_markdown = f.read()

                        result = {
                            "markdown": f"http://localhost:8000/api/download/{task_id}/markdown",
                            "json": f"http://localhost:8000/api/download/{task_id}/json",
                            "demo_markdown": demo_markdown,
                            "blocks": blocks_for_frontend,
                            "native_pages": native_pages
                        }
                        tasks[task_id]["result"] = result
                        logger.info(f"[DEBUG] Task {task_id} successfully reloaded result from disk - blocks: {len(blocks_for_frontend)}, native_pages: {len(native_pages)}")
                    except Exception as e:
                        logger.error(f"[DEBUG] Task {task_id} failed to reload result from disk: {e}")
                        return {
                            "status": "error",
                            "message": "任务完成但无法加载结果数据"
                        }
                else:
                    logger.warning(f"[DEBUG] Task {task_id} result files not found on disk either")
                    return {
                        "status": "error",
                        "message": "任务完成但没有返回结果数据"
                    }

            demo_markdown = result.get("demo_markdown", "")
            blocks = result.get("blocks", [])
            native_pages = result.get("native_pages", [])

            logger.info(f"[DEBUG] Task {task_id} - demo_markdown length: {len(demo_markdown)}, blocks count: {len(blocks)}, native_pages count: {len(native_pages)}")

            return {
                "status": "completed",
                "download_urls": {
                    "markdown": result.get("markdown"),
                    "json": result.get("json")
                },
                "demo_markdown": demo_markdown,
                "blocks": blocks,
                "native_pages": native_pages,
                "has_content": bool(demo_markdown.strip() or blocks)
            }

        if current_status == "failed":
            logger.info(f"[DEBUG] Task {task_id} returning failed status")
            return {"status": "failed", "message": task.get("message", "处理失败")}

        if current_status == "cancelled":
            logger.info(f"[DEBUG] Task {task_id} returning cancelled status")
            return {"status": "failed", "message": "任务已被取消"}

        if current_status == "uploaded":
            logger.info(f"[DEBUG] Task {task_id} is uploaded, waiting for parse")
            return {
                "status": "uploaded",
                "message": "文件已上传，点击开始解析"
            }

        if current_status == "pending":
            queue_size = task_queue.qsize()
            logger.info(f"[DEBUG] Task {task_id} is pending, queue size: {queue_size}")
            return {
                "status": "pending",
                "message": f"等待处理... (队列中还有 {queue_size} 个任务)"
            }

        if is_processing:
            elapsed = time.time() - task.get("start_time", time.time())
            filename = task.get("filename", "")
            is_pdf = filename.lower().endswith('.pdf')

            progress_info = task.get("progress", {})

            if progress_info:
                return {
                    "status": "processing",
                    "message": progress_info.get("message", f"正在处理... ({int(elapsed)}秒)"),
                    "progress": {
                        "current_page": progress_info.get("current_page", 0),
                        "total_pages": progress_info.get("total_pages", 0),
                        "stage": progress_info.get("stage", "unknown")
                    }
                }

            if is_pdf:
                page_count = 1
                try:
                    page_count = get_pdf_page_count(task["file_path"])
                except:
                    pass

                if elapsed < 2:
                    return {"status": "processing", "message": "正在初始化解析器..."}
                elif elapsed < 10:
                    return {"status": "processing", "message": f"正在转换PDF为图片 (共{page_count}页)..."}
                else:
                    return {"status": "processing", "message": f"正在解析文档... ({int(elapsed)}秒)"}
            else:
                if elapsed < 5:
                    return {"status": "processing", "message": "正在初始化解析器..."}
                elif elapsed < 30:
                    return {"status": "processing", "message": f"正在解析文档... ({int(elapsed)}秒)"}
                else:
                    return {"status": "processing", "message": f"正在处理中... ({int(elapsed)}秒)"}

        logger.info(f"[DEBUG] Task {task_id} in unknown state: {current_status}")
        return {"status": "uploaded", "message": "文件已上传，等待解析"}

@app.get("/api/download/{task_id}/{file_type}")
async def download_file(task_id: str, file_type: str):
    current_time = time.strftime("%Y-%m-%d %H:%M:%S")
    output_task_dir = OUTPUT_DIR / task_id

    file_mapping = {
        "markdown": "result.md",
        "json": "result.json"
    }

    if file_type not in file_mapping:
        logger.warning(f"[{current_time}] [DOWNLOAD] ❌ 下载失败: 文件类型错误 | 任务ID: {task_id} | 类型: {file_type}")
        return {"error": "文件类型错误"}

    file_path = output_task_dir / file_mapping[file_type]

    if not file_path.exists():
        logger.warning(f"[{current_time}] [DOWNLOAD] ❌ 下载失败: 文件不存在 | 任务ID: {task_id} | 文件: {file_mapping[file_type]}")
        return {"error": "文件不存在"}

    with task_lock:
        sanitized_filename = tasks.get(task_id, {}).get("filename", "unknown")

    base_filename = sanitized_filename.rsplit('.', 1)[0] if '.' in sanitized_filename else sanitized_filename

    def encode_filename_for_download(filename: str) -> str:
        """为 HTTP Content-Disposition 头部编码文件名，支持中文"""
        try:
            encoded = filename.encode('utf-8').decode('latin1')
            return f"attachment; filename=\"{encoded}\""
        except (UnicodeEncodeError, UnicodeDecodeError):
            import urllib.parse
            encoded_name = urllib.parse.quote(filename, safe='')
            return f"attachment; filename*=UTF-8''{encoded_name}"

    if file_type == "markdown":
        imgs_dir = output_task_dir / "imgs"
        if imgs_dir.exists() and any(imgs_dir.iterdir()):
            import zipfile
            from io import BytesIO

            md_content = file_path.read_text(encoding='utf-8')
            md_content = md_content.replace('imgs/', './imgs/')

            zip_buffer = BytesIO()
            with zipfile.ZipFile(zip_buffer, 'w', zipfile.ZIP_DEFLATED) as zipf:
                zipf.writestr(f"{base_filename}.md", md_content)

                for img_file in imgs_dir.glob('*'):
                    if img_file.is_file():
                        zipf.write(img_file, f"imgs/{img_file.name}")

            zip_buffer.seek(0)

            download_filename = f"{base_filename}.zip"
            logger.info(f"[{current_time}] [DOWNLOAD] 📥 开始下载: {download_filename} (包含MD和图片) | 任务ID: {task_id}")

            from fastapi.responses import StreamingResponse
            return StreamingResponse(
                zip_buffer,
                media_type='application/zip',
                headers={'Content-Disposition': encode_filename_for_download(download_filename)}
            )
        else:
            download_filename = f"{base_filename}.md"
    else:
        download_filename_mapping = {
            "markdown": f"{base_filename}.md",
            "json": f"{base_filename}.json"
        }
        download_filename = download_filename_mapping[file_type]

    file_size = os.path.getsize(file_path)
    file_size_kb = file_size / 1024

    logger.info(f"[{current_time}] [DOWNLOAD] 📥 开始下载: {download_filename} | 任务ID: {task_id} | 文件类型: {file_mapping[file_type]} | 大小: {file_size_kb:.2f} KB")

    response = FileResponse(file_path, filename=download_filename, headers={
        'Content-Disposition': encode_filename_for_download(download_filename)
    })

    logger.info(f"[{current_time}] [DOWNLOAD] ✅ 下载完成: {download_filename} | 任务ID: {task_id} | 文件类型: {file_mapping[file_type]}")

    return response

@app.get("/api/file/{task_id}/{filename}")
async def serve_uploaded_file(task_id: str, filename: str):
    for file_path in UPLOAD_DIR.glob(f"{task_id}_*"):
        if file_path.name.endswith(filename.split('.')[-1]):
            return FileResponse(file_path)

    return {"error": "文件不存在"}

@app.get("/api/output/{task_id}/imgs/{filename}")
async def serve_output_image(task_id: str, filename: str):
    imgs_dir = OUTPUT_DIR / task_id / "imgs"
    if not imgs_dir.exists():
        return {"error": "图片目录不存在"}

    for file_path in imgs_dir.glob(filename):
        if file_path.is_file():
            return FileResponse(file_path)

    return {"error": "图片文件不存在"}

@app.get("/api/uploads/{task_id}")
async def get_upload_info(task_id: str):
    for file_path in UPLOAD_DIR.glob(f"{task_id}_*"):
        return {"fileName": file_path.name.split('_', 1)[1] if '_' in file_path.name else file_path.name}
    return {"error": "文件不存在"}

@app.get("/api/pdfinfo/{task_id}")
async def get_pdf_info(task_id: str):
    with task_lock:
        if task_id not in tasks:
            return {"error": "任务不存在"}

        task = tasks[task_id]
        file_path = task.get("file_path")

        if not file_path or not os.path.exists(file_path):
            return {"error": "文件不存在"}

        file_ext = os.path.splitext(file_path)[1].lower()

        if file_ext == '.pdf':
            page_count = get_pdf_page_count(file_path)
            return {
                "total_pages": page_count,
                "filename": task.get("filename", "")
            }
        else:
            try:
                img = Image.open(file_path)
                return {
                    "total_pages": 1,
                    "width": img.width,
                    "height": img.height,
                    "filename": task.get("filename", "")
                }
            except Exception as e:
                return {"error": f"无法获取文件信息: {str(e)}"}

@app.post("/api/cleanup/{task_id}")
async def cleanup_task(task_id: str):
    """Clean up all files for a specific task."""
    with task_lock:
        if task_id not in tasks:
            return {"status": "ok", "message": "Task not found, cleanup skipped"}

        cleanup_task_all_files(task_id)
        del tasks[task_id]

    save_tasks_to_disk()
    return {"status": "ok", "message": "Cleanup completed"}

@app.post("/api/cancel/{task_id}")
async def cancel_task(task_id: str):
    """Cancel a task if it's still processing or queued."""
    with task_lock:
        if task_id not in tasks:
            return {"status": "failed", "message": "Task not found"}

        task = tasks[task_id]

        if task["status"] == "completed":
            return {"status": "failed", "message": "Task already completed"}

        if task["status"] == "failed":
            return {"status": "failed", "message": "Task already failed"}

        if task["status"] == "cancelled":
            return {"status": "failed", "message": "Task already cancelled"}

        task["status"] = "cancelled"
        logger.info(f"Task {task_id} cancelled")

    save_tasks_to_disk()
    return {"status": "ok", "message": "Task cancelled"}

@app.delete("/api/task/{task_id}")
async def delete_task(task_id: str):
    """Delete a task and clean up its files."""
    with task_lock:
        if task_id in tasks:
            cleanup_task_all_files(task_id)
            del tasks[task_id]

    save_tasks_to_disk()
    return {"status": "ok"}

@app.get("/api/queue/size")
async def get_queue_size():
    """Get the current queue size."""
    return {"queue_size": task_queue.qsize()}

@app.post("/api/reset")
async def reset_system():
    """Reset the entire system, clearing all tasks and queue."""
    global processor_running, current_processing_task

    logger.info("Resetting system...")

    with task_lock:
        for task_id in list(tasks.keys()):
            cleanup_task_all_files(task_id)
        tasks.clear()

    with processing_lock:
        current_processing_task = None

    while not task_queue.empty():
        try:
            task_queue.get_nowait()
        except Empty:
            break

    if TASKS_FILE.exists():
        TASKS_FILE.unlink()

    logger.info("System reset completed")
    return {"status": "ok", "message": "System reset completed"}

if __name__ == "__main__":
    os.environ["PYTHONIOENCODING"] = "utf-8"

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    print("=" * 60)
    print("PaddleOCR 文档解析后端服务 (使用 PaddleOCR-VL)")
    print("=" * 60)

    load_tasks_from_disk()
    start_cleanup_scheduler()
    cleanup_all()
    start_task_processor()

    save_thread = threading.Thread(target=save_tasks_periodically, daemon=True)
    save_thread.start()

    config = uvicorn.Config(
        app,
        host="0.0.0.0",
        port=8000,
        log_config={
            "version": 1,
            "disable_existing_loggers": False,
            "formatters": {
                "default": {
                    "()": "uvicorn.logging.DefaultFormatter",
                    "fmt": "%(asctime)s - %(levelname)s - %(message)s",
                    "use_colors": False,
                },
                "access": {
                    "()": "uvicorn.logging.AccessFormatter",
                    "fmt": "%(asctime)s - %(message)s",
                    "use_colors": False,
                },
                "app": {
                    "format": "%(asctime)s - %(levelname)s - %(message)s",
                },
            },
            "handlers": {
                "default": {
                    "formatter": "default",
                    "class": "logging.StreamHandler",
                    "stream": "ext://sys.stderr",
                },
                "access": {
                    "formatter": "access",
                    "class": "logging.StreamHandler",
                    "stream": "ext://sys.stdout",
                },
                "app": {
                    "formatter": "app",
                    "class": "logging.StreamHandler",
                    "stream": "ext://sys.stderr",
                },
            },
            "loggers": {
                "uvicorn": {"handlers": ["default"], "level": "INFO"},
                "uvicorn.error": {"level": "INFO"},
                "uvicorn.access": {"handlers": ["access"], "level": "INFO", "propagate": False},
                "": {"handlers": ["app"], "level": "INFO"},
            },
        },
        access_log=False
    )

    print("Starting server...")
    print("Server running on: http://localhost:8000")
    print("Press CTRL+C to stop")
    print("=" * 60)

    server = uvicorn.Server(config)
    server.run()
