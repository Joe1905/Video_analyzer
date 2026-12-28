"""Local, bounded text import for workbench manuscripts."""

import io
import json
import re
import subprocess
import sys
import warnings
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

from chat_files import clean_filename, validate_document
from production_auth import WorkbenchError


MAX_FILE = 8 * 1024 * 1024
MAX_SOURCE = 16_000
WORD = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def source_text(value):
    if not isinstance(value, str) or "\x00" in value:
        raise WorkbenchError("原稿正文无效")
    value = value.replace("\r\n", "\n").replace("\r", "\n")
    if len(value) > MAX_SOURCE:
        raise WorkbenchError(f"原稿有 {len(value)} 字符，项目上限为 {MAX_SOURCE}。请调整正文后重试，未保存任何截断内容", 422)
    return value


def from_docx(data):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        document = archive.getinfo("word/document.xml")
        if document.file_size > 4 * 1024 * 1024:
            raise ValueError("DOCX 正文解压后过大")
        xml = archive.read(document)
    if re.search(br"<!DOCTYPE|<!ENTITY", xml.replace(b"\0", b""), re.I):
        raise ValueError("DOCX 包含不受支持的 XML 声明")
    body = ET.fromstring(xml).find(f"{WORD}body")
    if body is None:
        raise ValueError("DOCX 缺少正文")

    def run_content(element):
        for child in element:
            if child.tag == WORD + "p":
                continue
            yield child
            yield from run_content(child)

    lines = []
    for paragraph in body.iter(f"{WORD}p"):
        parts = []
        for node in run_content(paragraph):
            if node.tag == f"{WORD}t":
                parts.append(node.text or "")
            elif node.tag in (f"{WORD}br", f"{WORD}cr"):
                parts.append("\n")
            elif node.tag == f"{WORD}tab":
                parts.append("\t")
        lines.append("".join(parts))
    return "\n".join(lines)


def read_pdf(data):
    try:
        process = subprocess.run([sys.executable, __file__], input=data, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, timeout=16, check=True)
        result = json.loads(process.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise WorkbenchError("PDF 无法安全解析或超过读取时限。请导出文字版 PDF 或 TXT 后重试", 422) from exc
    if "error" in result:
        raise WorkbenchError(result["error"], 422)
    return result["source"], result["warning"]


def parse_upload(filename, data):
    try:
        name = clean_filename(filename)
        if Path(name).suffix.lower() not in {".txt", ".md", ".docx", ".pdf"}:
            raise ValueError("原稿文件仅支持 TXT、MD、DOCX 和文字版 PDF")
        suffix = validate_document(name, data)
        warning = ""
        if suffix == ".docx":
            text = from_docx(data)
        elif suffix == ".pdf":
            text, warning = read_pdf(data)
        else:
            encoding = "utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
            text = data.decode(encoding)
    except UnicodeDecodeError as exc:
        raise WorkbenchError("文字文件编码不可读，请另存为 UTF-8 或带 BOM 的 UTF-16 后重试", 422) from exc
    except (ValueError, ET.ParseError, zipfile.BadZipFile, RuntimeError, NotImplementedError) as exc:
        raise WorkbenchError(str(exc) if type(exc) is ValueError else "DOCX 正文无法读取，请检查文件格式或另存为 TXT", 422) from exc
    if not text.strip():
        raise WorkbenchError("文件没有可提取的正文。扫描件请先转成文字版再导入", 422)
    return {"name":name, "source":source_text(text), "warning":warning}


def pdf_text(data):
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted:
        return {"error":"PDF 已加密，请先另存为可读副本"}
    if len(reader.pages) > 100:
        return {"error":"PDF 超过 100 页，请选择含原稿的部分另存后导入"}
    lines, empty = [], []
    length = 0
    for index, page in enumerate(reader.pages, 1):
        text = page.extract_text() or ""
        if not text.strip():
            empty.append(str(index))
        lines.append(text)
        length += len(text) + (2 if index > 1 else 0)
        if length > MAX_SOURCE:
            return {"error":f"PDF 提取正文超过 {MAX_SOURCE} 字符，请单独导出原稿页。未截断或覆盖"}
    warning = "这些页没有可提取文字，可能是扫描件或空白页：" + "、".join(empty) if empty else ""
    return {"source":"\n\n".join(lines), "warning":warning}


if __name__ == "__main__":
    import resource

    resource.setrlimit(resource.RLIMIT_AS, (768 * 1024 * 1024,) * 2)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        print(json.dumps(pdf_text(sys.stdin.buffer.read(MAX_FILE + 1)), ensure_ascii=True))
