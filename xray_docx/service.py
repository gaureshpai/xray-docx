"""Read-only OOXML package inspection. Never extract untrusted ZIP paths to disk."""

import hashlib
import io
import json
import posixpath
import stat
import struct
import zipfile
import zlib
from pathlib import PurePosixPath
from xml.etree import ElementTree as ET

from .models import DEFAULT_LIMITS, DocxError

WORD_NAMESPACES = {
    "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "http://purl.oclc.org/ooxml/wordprocessingml/main",
}
REL_NAMESPACES = {
    "http://schemas.openxmlformats.org/package/2006/relationships",
    "http://purl.oclc.org/ooxml/package/relationships",
}
MC_NAMESPACE = "http://schemas.openxmlformats.org/markup-compatibility/2006"
CONTENT_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
DOC_TYPES = {
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml",
}
OFFICE_DOCUMENT = {
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument",
    "http://purl.oclc.org/ooxml/officeDocument/relationships/officeDocument",
}
REVISION_TYPES = {
    "ins",
    "del",
    "moveFrom",
    "moveTo",
    "rPrChange",
    "pPrChange",
    "tblPrChange",
    "tblGridChange",
    "trPrChange",
    "tcPrChange",
    "sectPrChange",
    "numberingChange",
    "cellIns",
    "cellDel",
    "cellMerge",
    "customXmlInsRangeStart",
    "customXmlDelRangeStart",
    "customXmlMoveFromRangeStart",
    "customXmlMoveToRangeStart",
}

# ElementTree otherwise rewrites snippets with generated ns0/ns1 prefixes.
for _prefix, _uri in {
    "w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "mc": MC_NAMESPACE,
    "m": "http://schemas.openxmlformats.org/officeDocument/2006/math",
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "pic": "http://schemas.openxmlformats.org/drawingml/2006/picture",
    "wp": "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing",
    "wps": "http://schemas.microsoft.com/office/word/2010/wordprocessingShape",
    "w14": "http://schemas.microsoft.com/office/word/2010/wordml",
    "w15": "http://schemas.microsoft.com/office/word/2012/wordml",
    "v": "urn:schemas-microsoft-com:vml",
    "o": "urn:schemas-microsoft-com:office:office",
}.items():
    ET.register_namespace(_prefix, _uri)


def media_type(value):
    return (value or "").split(";", 1)[0].strip().lower()


def word_name(node):
    namespace, _, name = node.tag.removeprefix("{").partition("}")
    return name if namespace in WORD_NAMESPACES else None


def removed_container(node, cache):
    name = word_name(node)
    if name not in {"tr", "tc"}:
        return False
    if node not in cache:
        prefix = node.tag.split("}")[0] + "}"
        properties = node.find(prefix + ("trPr" if name == "tr" else "tcPr"))
        cache[node] = (
            properties is not None and properties.find(prefix + ("del" if name == "tr" else "cellDel")) is not None
        )
    return cache[node]


def current_children(node):
    """Skip mc:Fallback when mc:Choice already holds the same content."""
    if node.tag == f"{{{MC_NAMESPACE}}}AlternateContent" and node.find(f"{{{MC_NAMESPACE}}}Choice") is not None:
        return [child for child in node if child.tag != f"{{{MC_NAMESPACE}}}Fallback"]
    return node


def superseded_fallback(node, parents):
    parent = parents.get(node)
    return (
        node.tag == f"{{{MC_NAMESPACE}}}Fallback"
        and parent is not None
        and parent.find(f"{{{MC_NAMESPACE}}}Choice") is not None
    )


def snippet(node):
    """Serialize one element without the text that follows it in its parent."""
    tail, node.tail = node.tail, None
    try:
        return ET.tostring(node, encoding="unicode")
    finally:
        node.tail = tail


def review_text_root(node, parents):
    properties = parents.get(node)
    container = parents.get(properties)
    if properties is None or container is None:
        return node
    prefix = node.tag.split("}")[0] + "}"
    if node.tag == prefix + "del" and properties.tag == prefix + "trPr" and container.tag == prefix + "tr":
        return container
    if node.tag == prefix + "cellDel" and properties.tag == prefix + "tcPr" and container.tag == prefix + "tc":
        return container
    return node


def text_projection(root, *, removed=False, nested_paragraphs=True, removal_cache=None):
    cache = {} if removal_cache is None else removal_cache
    chunks, stack = [], [root]
    paragraphs = 0
    while stack:
        node = stack.pop()
        name = word_name(node)
        if not removed and (name in {"del", "moveFrom"} or removed_container(node, cache)):
            continue
        if not nested_paragraphs and node is not root and name == "p":
            continue
        # w:tabs defines tab stops; only w:tab inside a run is a character.
        if name == "tabs":
            continue
        if nested_paragraphs and name == "p":
            if paragraphs:
                chunks.append("\n")
            paragraphs += 1
        if name == "t" or (removed and name == "delText"):
            chunks.append("".join(node.itertext()))
            continue
        if name in {"tab", "ptab"}:
            chunks.append("\t")
        if name in {"br", "cr"}:
            chunks.append("\n")
        if name == "noBreakHyphen":
            chunks.append("\u2011")
        if name == "softHyphen":
            chunks.append("\u00ad")
        stack.extend(reversed(current_children(node)))
    return "".join(chunks)


def parse_xml(raw):
    # Decode before checking declarations, including UTF-16/32 input.
    try:
        if raw.startswith((b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff")):
            text = raw.decode("utf-32")
        elif raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            text = raw.decode("utf-16")
        else:
            text = raw.decode("utf-8-sig")
    except UnicodeError as exc:
        raise DocxError("XML must use UTF-8 or BOM-marked UTF-16/32.") from exc
    if "\x00" in text:
        raise DocxError("XML contains null bytes or an unsupported encoding.")
    if "<!DOCTYPE" in text.upper() or "<!ENTITY" in text.upper():
        raise DocxError("DTD and entity declarations are not accepted.")
    try:
        root = ET.fromstring(text)
        stack = [(root, 0)]
        while stack:
            node, depth = stack.pop()
            if depth > 100:
                raise DocxError("XML nesting exceeds the safety limit.")
            stack.extend((child, depth + 1) for child in node)
        return text, root
    except ET.ParseError as exc:
        raise DocxError(f"Malformed XML: {exc}") from exc


def safe_path(name):
    path = PurePosixPath(name)
    if (
        not name
        or "\\" in name
        or "\x00" in name
        or ":" in name
        or name.startswith("/")
        or any(x in ("", ".", "..") for x in name.rstrip("/").split("/"))
    ):
        raise DocxError("Unsafe archive path.")
    return path


def resolve_target(source, target):
    """Resolve an internal target, or None when it cannot name a package part."""
    base = "" if source == "/" or target.startswith("/") else posixpath.dirname(source)
    resolved = posixpath.normpath(posixpath.join(base, target.lstrip("/")))
    try:
        safe_path(resolved)
    except DocxError:
        return None
    return resolved


def inspect_docx(data, filename="document.docx", limits=DEFAULT_LIMITS):
    if not data or len(data) > limits.input_bytes:
        raise DocxError(f"Document must be between 1 and {limits.input_bytes:,} bytes.")
    if not filename.lower().endswith(".docx"):
        raise DocxError("Choose a .docx file. Legacy .doc and macro-enabled .docm are not supported.")
    try:
        return _inspect(data, filename, limits)
    except DocxError:
        raise
    except (
        zipfile.BadZipFile,
        RuntimeError,  # Includes NotImplementedError.
        EOFError,
        OSError,
        ValueError,  # Includes UnicodeError; zipfile raises it for corrupt offsets.
        struct.error,
        zlib.error,
    ) as exc:
        raise DocxError("Invalid, encrypted, corrupt, or unsupported ZIP archive.") from exc


def validate_entry(data, archive, entry):
    # Check the local header/name and entry overlap through the public ZIP API.
    with archive.open(entry):
        pass
    name_size, extra_size = struct.unpack_from("<HH", data, entry.header_offset + 26)
    start = entry.header_offset + 30 + name_size + extra_size
    end = start + entry.compress_size
    if end > len(data):
        raise DocxError("Archive entry size mismatch.")
    remaining, crc = entry.file_size, 0

    def consume(chunk):
        nonlocal remaining, crc
        remaining -= len(chunk)
        if remaining < 0:
            raise DocxError("Archive entry size mismatch.")
        crc = zlib.crc32(chunk, crc)

    if entry.compress_type == zipfile.ZIP_STORED:
        if entry.compress_size != entry.file_size:
            raise DocxError("Archive entry size mismatch.")
        for offset in range(start, end, 1_048_576):
            consume(memoryview(data)[offset : min(offset + 1_048_576, end)])
    else:
        # ZipExtFile caps output at file_size, hiding forged prefix-size/CRC pairs.
        # Read the raw stream with bounded output and verify its actual end.
        inflater = zlib.decompressobj(-15)
        for offset in range(start, end, 65_536):
            chunk = memoryview(data)[offset : min(offset + 65_536, end)]
            while True:
                limit = min(1_048_576, remaining + 1)
                output = inflater.decompress(chunk, limit)
                consume(output)
                if inflater.unused_data:
                    raise zipfile.BadZipFile("Trailing compressed entry data.")
                if inflater.unconsumed_tail:
                    chunk = inflater.unconsumed_tail
                elif not inflater.eof and len(output) == limit:
                    chunk = b""
                else:
                    break
        if not inflater.eof:
            raise zipfile.BadZipFile("Truncated compressed entry.")
    if remaining:
        raise DocxError("Archive entry size mismatch.")
    if crc != entry.CRC:
        raise zipfile.BadZipFile("Entry CRC mismatch.")


def _inspect(data, filename, limits):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        entries = archive.infolist()
        if len(entries) > limits.entries:
            raise DocxError("Too many archive entries.")
        seen = set()
        expanded = 0
        for entry in entries:
            # ZipInfo.filename truncates at NUL; validate the original catalog name.
            safe_path(entry.orig_filename)
            safe_path(entry.filename)
            if entry.filename in seen:
                raise DocxError("Duplicate archive entry.")
            seen.add(entry.filename)
            if stat.S_ISLNK(entry.external_attr >> 16) or entry.flag_bits & 1:
                raise DocxError("Symlinks and encrypted entries are not accepted.")
            if entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                raise DocxError("Unsupported ZIP compression method.")
            expanded += entry.file_size
            if expanded > limits.expanded_bytes:
                raise DocxError("Expanded archive exceeds the safety limit.")
        if "[Content_Types].xml" not in seen or "_rels/.rels" not in seen:
            raise DocxError("Not an OOXML package: content types and package relationships are required.")
        for entry in entries:
            validate_entry(data, archive, entry)
        if archive.getinfo("[Content_Types].xml").file_size > limits.xml_bytes:
            raise DocxError("Combined XML exceeds the safety limit.")
        _, content_root = parse_xml(archive.read("[Content_Types].xml"))
        if content_root.tag != f"{{{CONTENT_NS}}}Types":
            raise DocxError("Invalid content types root.")
        overrides = {
            x.get("PartName", "").lstrip("/"): x.get("ContentType", "")
            for x in content_root
            if x.tag == f"{{{CONTENT_NS}}}Override"
        }
        defaults = {
            x.get("Extension", "").lower(): x.get("ContentType", "")
            for x in content_root
            if x.tag == f"{{{CONTENT_NS}}}Default"
        }
        parts, roots = [], {}
        xml_size = 0
        for entry in entries:
            if entry.is_dir():
                continue
            name = entry.filename
            content_type = overrides.get(
                name, defaults.get(name.rsplit(".", 1)[-1].lower(), "application/octet-stream")
            )
            normalized_type = media_type(content_type)
            is_xml = (
                name.lower().endswith((".xml", ".rels"))
                or normalized_type in {"application/xml", "text/xml"}
                or normalized_type.endswith("+xml")
            )
            part = {
                "path": name,
                "bytes": entry.file_size,
                "compressedBytes": entry.compress_size,
                "kind": "xml" if is_xml else "binary",
                "contentType": content_type,
            }
            if is_xml:
                xml_size += entry.file_size
                if xml_size > limits.xml_bytes:
                    raise DocxError("Combined XML exceeds the safety limit.")
                # Read at most declared size + 1 and validate CRC via ZipFile.
                with archive.open(entry) as source:
                    raw = source.read(min(entry.file_size + 1, limits.xml_bytes + 1))
                if len(raw) != entry.file_size:
                    raise DocxError("Archive entry size mismatch.")
                text, root = parse_xml(raw)
                roots[name] = root
                part.update(
                    xml=text,
                    sha256=hashlib.sha256(raw).hexdigest(),
                    encoding="utf-8"
                    if not raw.startswith((b"\xff\xfe", b"\xfe\xff", b"\x00\x00\xfe\xff"))
                    else "unicode-bom",
                )
            parts.append(part)
        content_root = roots["[Content_Types].xml"]
        if content_root.tag != f"{{{CONTENT_NS}}}Types":
            raise DocxError("Invalid content types root.")
        relationships = []
        main_path = None
        for name, root in roots.items():
            if not name.endswith(".rels"):
                continue
            ns = root.tag.split("}")[0].lstrip("{")
            if ns not in REL_NAMESPACES or root.tag != f"{{{ns}}}Relationships":
                raise DocxError("Invalid relationships XML.")
            source = (
                "/"
                if name == "_rels/.rels"
                else str(PurePosixPath(name).parent.parent / PurePosixPath(name).name.removesuffix(".rels"))
            )
            for rel in root:
                if rel.tag != f"{{{ns}}}Relationship":
                    continue
                target = rel.get("Target", "")
                external = rel.get("TargetMode") == "External"
                resolved = None if external else resolve_target(source, target)
                item = {
                    "source": source,
                    "id": rel.get("Id"),
                    "type": rel.get("Type", "").rsplit("/", 1)[-1],
                    "target": target,
                    "external": external,
                    "resolved": resolved,
                    "exists": None if external else resolved in seen,
                }
                relationships.append(item)
                if source == "/" and rel.get("Type") in OFFICE_DOCUMENT and not external:
                    if resolved is None:
                        raise DocxError("The main document relationship target is invalid.")
                    if main_path:
                        raise DocxError("Multiple main document relationships.")
                    main_path = resolved
        if not main_path or main_path not in roots:
            raise DocxError("Package does not contain its main office document XML.")
        if media_type(overrides.get(main_path)) not in DOC_TYPES:
            raise DocxError("This package is not a macro-free DOCX document.")
        main = roots[main_path]
        ns = main.tag.split("}")[0].lstrip("{")
        if ns not in WORD_NAMESPACES or main.tag != f"{{{ns}}}document":
            raise DocxError("Invalid WordprocessingML document root.")

        def q(tag):
            return f"{{{ns}}}{tag}"

        paragraphs = []
        removal_cache = {}
        parents = {child: parent for parent in main.iter() for child in parent}
        for index, paragraph in enumerate(main.iter(q("p"))):
            ancestor = parents.get(paragraph)
            removed = False
            while ancestor is not None:
                if (
                    word_name(ancestor) in {"del", "moveFrom"}
                    or removed_container(ancestor, removal_cache)
                    or superseded_fallback(ancestor, parents)
                ):
                    removed = True
                    break
                ancestor = parents.get(ancestor)
            text = "" if removed else text_projection(paragraph, nested_paragraphs=False, removal_cache=removal_cache)
            paragraphs.append({"index": index, "text": text, "xml": snippet(paragraph)})
        comments, revisions = [], []
        comment_targets = {r["resolved"] for r in relationships if not r["external"] and r["type"] == "comments"}
        for part in parts:
            path = part["path"]
            if path not in roots or not (
                path == main_path
                or "wordprocessingml" in media_type(part["contentType"])
                or path in comment_targets
                or PurePosixPath(path).name.lower().startswith("comments")
            ):
                continue
            review_parents = (
                parents if path == main_path else {child: parent for parent in roots[path].iter() for child in parent}
            )
            for node in roots[path].iter():
                kind = word_name(node)
                if kind != "comment" and kind not in REVISION_TYPES:
                    continue
                namespace = node.tag.split("}")[0] + "}"
                record = {
                    "part": path,
                    **{key: node.get(namespace + key, "") for key in ("id", "author", "date")},
                    "text": text_projection(
                        review_text_root(node, review_parents),
                        removed=kind in {"del", "moveFrom", "cellDel"},
                        removal_cache=removal_cache,
                    ),
                    "xml": snippet(node),
                }
                if kind == "comment":
                    comments.append(record)
                else:
                    revisions.append({**record, "type": kind})
        warnings = [
            "Visual preview is a text projection, not a Word layout renderer.",
            "Raw XML is formatted for display; XML ZIP exports preserve original part bytes.",
        ]
        if any(r["external"] for r in relationships):
            warnings.append("External relationships are listed only; no links are fetched.")
        if any(r["exists"] is False for r in relationships):
            warnings.append("Some internal relationship targets are invalid or missing from the archive.")
        result = {
            "filename": PurePosixPath(filename.replace("\\", "/")).name,
            "mainPart": main_path,
            "compressedBytes": len(data),
            "expandedBytes": expanded,
            "parts": parts,
            "relationships": relationships,
            "paragraphs": paragraphs,
            "comments": comments,
            "revisions": revisions,
            "summary": {
                "parts": len(parts),
                "xmlParts": len(roots),
                "paragraphs": len(paragraphs),
                "runs": sum(1 for _ in main.iter(q("r"))),
                "tables": sum(1 for _ in main.iter(q("tbl"))),
                "media": sum(1 for p in parts if "/media/" in p["path"]),
            },
            "steps": [
                {
                    "title": "Open ZIP container",
                    "detail": f"{len(data):,} bytes received; {len(parts)} package parts found.",
                },
                {
                    "title": "Validate package",
                    "detail": "Checked paths, expansion limits, content types, XML and document relationships.",
                },
                {"title": "Locate document", "detail": f"Root relationship resolves to {main_path}."},
                {
                    "title": "Read XML parts",
                    "detail": f"{len(roots)} XML / relationship parts decoded without changing source text.",
                },
                {
                    "title": "Map document text",
                    "detail": f"{len(paragraphs)} paragraphs mapped to WordprocessingML snippets.",
                },
            ],
            "warnings": warnings,
        }
        # Undecodable filename bytes arrive as surrogates, which strict UTF-8 refuses.
        if len(json.dumps(result, ensure_ascii=False).encode("utf-8", "surrogatepass")) > limits.response_bytes:
            raise DocxError("Inspection result exceeds the response limit.")
        return result


def xml_bundle(data, filename="document.docx", limits=DEFAULT_LIMITS):
    result = inspect_docx(data, filename, limits)
    output = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as source, zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as target:
        for part in result["parts"]:
            if part["kind"] == "xml":
                target.writestr(part["path"], source.read(part["path"]))
    return output.getvalue()


def xml_part(data, path, filename="document.docx", limits=DEFAULT_LIMITS):
    """Return original bytes for one validated XML part."""
    result = inspect_docx(data, filename, limits)
    if not any(p["path"] == path and p["kind"] == "xml" for p in result["parts"]):
        raise DocxError("XML part not found.")
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        return archive.read(path)
