"""Local subprocess entry point for bounded widget document extraction."""

import io
import re
import sys
import zipfile
from xml.etree import ElementTree


INPUT_LIMIT = 20 * 1024 * 1024
EXPANDED_LIMIT = 24 * 1024 * 1024
TEXT_LIMIT = 60 * 1024
OFFICE_PARTS = {
    'docx': (r'word/document\.xml',),
    'xlsx': (r'xl/sharedStrings\.xml', r'xl/worksheets/sheet[0-9]+\.xml'),
    'pptx': (r'ppt/slides/slide[0-9]+\.xml',),
}
OFFICE_CONTENT_TYPES = {
    'docx': b'wordprocessingml.document.main+xml',
    'xlsx': b'spreadsheetml.sheet.main+xml',
    'pptx': b'presentationml.presentation.main+xml',
}


def extract(data, kind):
    remaining = TEXT_LIMIT
    parts = []

    def append(text):
        nonlocal remaining
        if text:
            remaining -= len(text.encode('utf-8')) + 1
            if remaining < 0:
                raise ValueError('Extracted text is too large')
            parts.append(text)

    if kind == 'pdf':
        if not data.startswith(b'%PDF-'):
            raise ValueError('Invalid PDF')
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted or len(reader.pages) > 256:
            raise ValueError('Unsupported PDF')
        for page in reader.pages:
            append(page.extract_text())
    elif kind in OFFICE_PARTS:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            entries = archive.infolist()
            names = archive.namelist()
            if (len(entries) > 1024 or len(set(names)) != len(names)
                    or sum(entry.file_size for entry in entries) > EXPANDED_LIMIT
                    or '[Content_Types].xml' not in names):
                raise ValueError('Unsupported Office archive')
            matching = sorted(name for name in names if any(re.fullmatch(pattern, name) for pattern in OFFICE_PARTS[kind]))
            if not matching or OFFICE_CONTENT_TYPES[kind] not in archive.read('[Content_Types].xml'):
                raise ValueError('Office type does not match content')
            for name in matching:
                xml = archive.read(name).decode('utf-8-sig')
                if '<!DOCTYPE' in xml or '<!ENTITY' in xml:
                    raise ValueError('Unsupported XML declaration')
                for node in ElementTree.fromstring(xml).iter():
                    if node.tag.rsplit('}', 1)[-1] in {'t', 'v'}:
                        append(node.text)
    elif kind in {'txt', 'csv'}:
        text = data.decode('utf-8-sig')
        if any(ord(char) < 32 and char not in '\r\n\t' for char in text):
            raise ValueError('File is not plain text')
        append(text)
    else:
        raise ValueError('Unsupported file type')
    return '\n'.join(parts).strip()


if __name__ == '__main__':
    try:
        if sys.platform != 'win32':
            import resource

            resource.setrlimit(resource.RLIMIT_AS, (512 * 1024 * 1024, 512 * 1024 * 1024))
        body = sys.stdin.buffer.read(INPUT_LIMIT + 1)
        if len(body) > INPUT_LIMIT:
            raise ValueError('File exceeds the input limit')
        sys.stdout.buffer.write(extract(body, sys.argv[1]).encode('utf-8'))
    except Exception:
        sys.exit(1)
