#!/usr/bin/env python3
"""
wiki_graph.py — Genera graph.json + lint ligero para Ateneo-KB.

Uso:
    python 04_ops/scripts/wiki_graph.py           # genera graph.json + lint warnings
    python 04_ops/scripts/wiki_graph.py --strict  # falla (exit 1) si hay warnings

Se ejecuta automaticamente como pre-commit hook.
"""

from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
WIKI_DIR = REPO_ROOT / "02_wiki"
RAW_REFERENCE_DIR = REPO_ROOT / "01_raw" / "reference-links"
OUTPUT_DIR = REPO_ROOT / "03_outputs"
INDEX_FILE = WIKI_DIR / "index.md"
GRAPH_OUTPUT = WIKI_DIR / "indices" / "graph.json"
BASELINE_FILE = REPO_ROOT / "04_ops" / "manifests" / "editorial-validity-baseline.json"

WIKILINK_RE = re.compile(r"\[\[([^\]|]+)(?:\|[^\]]+)?\]\]")
FRONTMATTER_RE = re.compile(r"^---\s*\n(.*?)\n---", re.DOTALL)
TITLE_RE = re.compile(r"^#\s+(.+)$", re.MULTILINE)
STAGE_ORDER = {"raw": 0, "fuente": 1, "curado": 2, "output": 3}


def _read_utf8(path: str | Path) -> str:
    with open(path, "rb") as f:
        raw = f.read()
    text = raw.decode("utf-8")
    if "\r" in text:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text


def _read_frontmatter_prefix(path: str) -> str | None:
    """Fast check for frontmatter in 03_outputs: returns decoded text prefix up through
    closing '---' (or full text if needed), or None if file does not start with '---'."""
    with open(path, "rb") as f:
        head = f.read(4096)
        if not head.startswith(b"---"):
            return None
        # Ensure we have the closing frontmatter delimiter before decoding.
        chunks = [head]
        while b"\n---" not in head and b"\r---" not in head:
            more = f.read(8192)
            if not more:
                break
            chunks.append(more)
            head = head[-4:] + more
    raw = b"".join(chunks) if len(chunks) > 1 else chunks[0]
    text = raw.decode("utf-8", errors="replace")
    if "\r" in text:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    return text


def _find_output_candidates_with_fuentes(output_dir: Path) -> list[tuple[str, str, str]] | None:
    """Use ripgrep to list only 03_outputs .md files containing 'fuentes:'. Returns None if rg unavailable."""
    rg = shutil.which("rg")
    if not rg:
        return None
    try:
        res = subprocess.run(
            [rg, "-a", "--no-ignore", "--hidden", "-l", "-F", "fuentes:", "-g", "*.md", str(output_dir)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
    except OSError:
        return None
    if res.returncode not in (0, 1):
        return None
    prefix = str(output_dir).rstrip("\\/")
    plen = len(prefix) + 1
    out = []
    for line in res.stdout.splitlines():
        if not line:
            continue
        sub_rel = line[plen:].replace("\\", "/")
        name = sub_rel.rsplit("/", 1)[-1]
        out.append((line, sub_rel, name[:-3]))
    return out


def _walk_md_rglob_order(root: Path, skip_root_index: bool = False):
    """Yield (abs_path_str, rel_posix, stem) in the same depth-first scandir order as Path.rglob('*.md')."""
    root_str = str(root)

    def _recurse(dir_path: str, rel_prefix: str):
        subdirs = []
        try:
            with os.scandir(dir_path) as it:
                for entry in it:
                    name = entry.name
                    if entry.is_dir(follow_symlinks=False):
                        if skip_root_index and not rel_prefix and name == "indices":
                            continue
                        subdirs.append((entry.path, f"{rel_prefix}{name}/"))
                    elif name.endswith(".md"):
                        if skip_root_index and not rel_prefix and name == "index.md":
                            continue
                        yield entry.path, f"{rel_prefix}{name}", name[:-3]
        except OSError:
            return
        for sub_path, sub_rel in subdirs:
            yield from _recurse(sub_path, sub_rel)

    yield from _recurse(root_str, "")


def _parse_frontmatter_block(block: str) -> dict:
    """Minimal YAML-like parser for flat frontmatter fields from an extracted block."""
    if not block:
        return {}

    meta = {}
    for line in block.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("-"):
            continue
        if ":" not in stripped:
            continue
        key, _, value = stripped.partition(":")
        meta[key.strip()] = value.strip().strip('"').strip("'")
    return meta


def frontmatter_block(text: str) -> str:
    match = FRONTMATTER_RE.match(text)
    return match.group(1) if match else ""


def parse_frontmatter(text: str) -> dict:
    """Minimal YAML-like parser for flat frontmatter fields."""
    return _parse_frontmatter_block(frontmatter_block(text))


def extract_wikilinks(text: str) -> list[str]:
    return WIKILINK_RE.findall(text)


def extract_title(text: str, fallback: str, body_start: int | None = None) -> str:
    if body_start is None:
        fm = FRONTMATTER_RE.match(text)
        body_start = fm.end() if fm else 0
    # Match behavior of FRONTMATTER_RE.sub("", text, count=1).lstrip() + TITLE_RE.search(body)
    n = len(text)
    pos = body_start
    while pos < n and text[pos].isspace():
        pos += 1
    if pos < n and text[pos] == "#":
        m = TITLE_RE.match(text, pos)
        if m:
            return m.group(1).strip()
    match = TITLE_RE.search(text, pos)
    return match.group(1).strip() if match else fallback


def normalize_path_ref(value: str) -> str:
    return value.strip().strip('"').strip("'").replace("\\", "/")


def extract_note_target(value: str) -> str:
    normalized = normalize_path_ref(value)
    match = WIKILINK_RE.search(normalized)
    if match:
        normalized = match.group(1)
    return Path(normalized).stem if normalized else ""


def load_validity_baseline() -> dict:
    if not BASELINE_FILE.exists():
        return {}
    try:
        payload = json.loads(BASELINE_FILE.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {}
    return payload.get("notes", {})


def _extract_source_refs_block(block: str) -> list[str]:
    """Extracts the refs listed under frontmatter `fuentes:` preserving order."""
    if not block or "fuentes:" not in block:
        return []

    refs = []
    seen = set()
    lines = block.splitlines()
    in_sources = False
    source_indent = 0

    def push(ref: str) -> None:
        if ref and ref not in seen:
            seen.add(ref)
            refs.append(ref)

    for raw_line in lines:
        stripped = raw_line.strip()
        indent = len(raw_line) - len(raw_line.lstrip())

        if not in_sources:
            if not stripped.startswith("fuentes:"):
                continue
            in_sources = True
            source_indent = indent
            tail = stripped.partition(":")[2].strip()
            if tail and tail != "[]":
                for link in extract_wikilinks(tail):
                    push(link)
                normalized = normalize_path_ref(tail)
                if normalized.startswith("01_raw/"):
                    push(normalized)
            continue

        if stripped and indent <= source_indent and not raw_line.lstrip().startswith("-"):
            break
        if not stripped or not raw_line.lstrip().startswith("-"):
            continue

        item = normalize_path_ref(raw_line.lstrip()[1:].strip())
        if not item:
            continue

        wikilinks = extract_wikilinks(item)
        if wikilinks:
            for link in wikilinks:
                push(link)
            continue

        if item.startswith("01_raw/"):
            push(item)

    return refs


def extract_source_refs(text: str) -> list[str]:
    """Extracts the refs listed under frontmatter `fuentes:` preserving order."""
    return _extract_source_refs_block(frontmatter_block(text))


def stage_for_wiki_rel(rel: str) -> str:
    if rel.startswith("01_raw/reference-links/"):
        return "raw"
    if rel.startswith("fuentes/"):
        return "fuente"
    return "curado"


def output_kind(rel: str) -> str:
    parts = rel.split("/")
    return parts[1] if len(parts) > 1 else "output"


def note_abs_path(rel: str) -> Path:
    if rel.startswith("01_raw/"):
        return REPO_ROOT / rel
    return WIKI_DIR / rel


def node_payload(stem: str, rel: str, cache: dict) -> dict:
    meta = cache["meta"]
    stage = stage_for_wiki_rel(rel)
    path_value = rel if rel.startswith("01_raw/") else f"02_wiki/{rel}"
    return {
        "id": stem,
        "label": cache["title"],
        "kind": "wiki" if not rel.startswith("01_raw/") else "raw-reference",
        "stage": stage,
        "path": path_value,
        "tipo": meta.get("tipo", ""),
        "confianza": meta.get("confianza", ""),
        "estado": meta.get("estado", ""),
        "vigencia": meta.get("vigencia", ""),
        "ultima_verificacion": meta.get("ultima_verificacion", ""),
        "superado_por": extract_note_target(meta.get("superado_por", "")),
    }


def build_lineage(all_files: dict, note_cache: dict) -> dict:
    lineage_nodes = {}
    lineage_edges = {}

    def ensure_node(node_id: str, payload: dict) -> None:
        if node_id not in lineage_nodes:
            lineage_nodes[node_id] = payload

    def add_edge(source: str, target: str, relation: str) -> None:
        key = (source, target, relation)
        lineage_edges[key] = lineage_edges.get(key, 0) + 1

    for stem in all_files:
        if stem not in lineage_nodes:
            lineage_nodes[stem] = node_payload(stem, all_files[stem][0], note_cache[stem])
        stage = lineage_nodes[stem]["stage"]

        for ref in note_cache[stem]["source_refs"]:
            if ref.startswith("01_raw/"):
                raw_id = f"raw:{ref}"
                if raw_id not in lineage_nodes:
                    lineage_nodes[raw_id] = {
                        "id": raw_id,
                        "label": Path(ref).stem,
                        "kind": "raw",
                        "stage": "raw",
                        "path": ref,
                        "tipo": "raw",
                        "confianza": "",
                        "estado": "inmutable",
                    }
                add_edge(raw_id, stem, "ingest")
                continue

            target = ref.split("/")[-1]
            if target not in all_files or target == stem:
                continue

            if target not in lineage_nodes:
                lineage_nodes[target] = node_payload(target, all_files[target][0], note_cache[target])
            source_tipo = note_cache[target]["meta"].get("tipo", "")
            relation = "promote" if source_tipo == "fuente" and stage != "fuente" else "derive"
            add_edge(target, stem, relation)

    output_entries = _find_output_candidates_with_fuentes(OUTPUT_DIR)
    if output_entries is None:
        output_entries = list(_walk_md_rglob_order(OUTPUT_DIR))

    def _scan_output(entry):
        md_path, sub_rel, md_stem = entry
        prefix = _read_frontmatter_prefix(md_path)
        if prefix is None:
            return None
        fm_match = FRONTMATTER_RE.match(prefix)
        if not fm_match:
            return None
        block = fm_match.group(1)
        source_refs = _extract_source_refs_block(block)
        if not source_refs:
            return None
        text = _read_utf8(md_path)
        return md_path, sub_rel, md_stem, block, fm_match.end(), source_refs, text

    with ThreadPoolExecutor(max_workers=8) as pool:
        scanned_outputs = pool.map(_scan_output, output_entries, chunksize=32)
        for item in scanned_outputs:
            if item is None:
                continue
            md_path, sub_rel, md_stem, block, fm_end, source_refs, text = item
            rel = f"03_outputs/{sub_rel}"
            meta = _parse_frontmatter_block(block)
            output_id = f"output:{rel}"
            ensure_node(
                output_id,
                {
                    "id": output_id,
                    "label": extract_title(text, md_stem.replace("-", " "), fm_end),
                    "kind": "output",
                    "stage": "output",
                    "path": rel,
                    "tipo": meta.get("tipo", output_kind(rel)),
                    "confianza": meta.get("confianza", ""),
                    "estado": meta.get("estado", ""),
                    "vigencia": meta.get("vigencia", ""),
                    "ultima_verificacion": meta.get("ultima_verificacion", ""),
                    "superado_por": extract_note_target(meta.get("superado_por", "")),
                },
            )

            for ref in source_refs:
                if ref.startswith("01_raw/"):
                    raw_id = f"raw:{ref}"
                    if raw_id not in lineage_nodes:
                        lineage_nodes[raw_id] = {
                            "id": raw_id,
                            "label": Path(ref).stem,
                            "kind": "raw",
                            "stage": "raw",
                            "path": ref,
                            "tipo": "raw",
                            "confianza": "",
                            "estado": "inmutable",
                        }
                    add_edge(raw_id, output_id, "cite")
                    continue

                target = ref.split("/")[-1]
                if target not in all_files:
                    continue

                if target not in lineage_nodes:
                    lineage_nodes[target] = node_payload(target, all_files[target][0], note_cache[target])
                add_edge(target, output_id, "publish")

    connected = set()
    for source, target, _relation in lineage_edges:
        connected.add(source)
        connected.add(target)

    nodes = [
        lineage_nodes[node_id]
        for node_id in sorted(
            connected,
            key=lambda node_id: (
                STAGE_ORDER.get(lineage_nodes[node_id]["stage"], 9),
                lineage_nodes[node_id]["label"].lower(),
                node_id,
            ),
        )
    ]
    edges = [
        {
            "source": source,
            "target": target,
            "relation": relation,
            "weight": weight,
        }
        for (source, target, relation), weight in sorted(lineage_edges.items())
    ]

    stats = {
        "nodes": len(nodes),
        "edges": len(edges),
        "raw_nodes": sum(1 for node in nodes if node["stage"] == "raw"),
        "fuente_nodes": sum(1 for node in nodes if node["stage"] == "fuente"),
        "curado_nodes": sum(1 for node in nodes if node["stage"] == "curado"),
        "output_nodes": sum(1 for node in nodes if node["stage"] == "output"),
    }

    return {
        "generated": "auto",
        "stages": ["raw", "fuente", "curado", "output"],
        "stats": stats,
        "nodes": nodes,
        "edges": edges,
    }


def build_graph() -> tuple[dict, list[str]]:
    """Returns (graph_data, warnings)."""
    nodes = {}
    edge_weights = {}
    warnings = []
    baseline = load_validity_baseline()

    all_files = {}
    abs_paths = {}
    note_cache = {}

    for abs_p, rel, stem in _walk_md_rglob_order(WIKI_DIR, skip_root_index=True):
        all_files.setdefault(stem, []).append(rel)
        abs_paths[rel] = abs_p

    if RAW_REFERENCE_DIR.exists():
        for abs_p, sub_rel, stem in _walk_md_rglob_order(RAW_REFERENCE_DIR):
            rel = f"01_raw/reference-links/{sub_rel}"
            all_files.setdefault(stem, []).append(rel)
            abs_paths[rel] = abs_p

    rel_list = list(abs_paths.keys())
    with ThreadPoolExecutor(max_workers=8) as pool:
        texts_by_rel = dict(zip(rel_list, pool.map(_read_utf8, (abs_paths[r] for r in rel_list), chunksize=32)))

    for stem, rels in all_files.items():
        all_links = []

        for index, rel in enumerate(rels):
            text = texts_by_rel[rel]
            if "[[" in text:
                all_links.extend(extract_wikilinks(text))

            if index == 0:
                fm_match = FRONTMATTER_RE.match(text)
                block = fm_match.group(1) if fm_match else ""
                meta = _parse_frontmatter_block(block)
                note_baseline = baseline.get(stem, {})
                if note_baseline:
                    meta = {
                        **note_baseline,
                        **meta,
                    }
                primary_rel = rel
                note_cache[stem] = {
                    "meta": meta,
                    "title": extract_title(text, stem.replace("-", " "), fm_match.end() if fm_match else 0),
                    "source_refs": _extract_source_refs_block(block),
                }

        node = node_payload(stem, primary_rel, note_cache[stem])
        node["title"] = note_cache[stem]["title"]
        node["dominio"] = note_cache[stem]["meta"].get("dominio", "")
        node["links_out"] = len(all_links)
        nodes[stem] = node

        for target in all_links:
            normalized = target.split("/")[-1].replace(".md", "")
            if normalized == stem or normalized.lower().endswith((".html", ".pdf", ".svg", ".png", ".jpg", ".jpeg")):
                continue
            edge_weights[(stem, normalized)] = edge_weights.get((stem, normalized), 0) + 1

    edges = [
        {"source": source, "target": target, "weight": weight}
        for (source, target), weight in sorted(edge_weights.items())
    ]

    broken = set()
    for edge in edges:
        target = edge["target"]
        if target not in all_files:
            broken.add((edge["source"], target))
    if broken:
        warnings.append(f"Wikilinks rotos ({len(broken)}):")
        for source, target in sorted(broken):
            warnings.append(f"  {source} -> [[{target}]]")

    linked_targets = {edge["target"] for edge in edges}
    index_text = INDEX_FILE.read_text(encoding="utf-8") if INDEX_FILE.exists() else ""
    index_stems = set(WIKILINK_RE.findall(index_text))
    orphans = []
    for stem in all_files:
        if all_files[stem][0].startswith("01_raw/"):
            continue
        if stem not in linked_targets and stem not in index_stems:
            orphans.append(stem)
    if orphans:
        warnings.append(f"Notas huerfanas ({len(orphans)}):")
        for orphan in sorted(orphans):
            warnings.append(f"  {orphan}")

    missing_from_index = []
    for stem in all_files:
        if all_files[stem][0].startswith("01_raw/"):
            continue
        if stem not in index_stems:
            missing_from_index.append(stem)
    if missing_from_index:
        warnings.append(f"Notas no listadas en index.md ({len(missing_from_index)}):")
        for missing in sorted(missing_from_index):
            warnings.append(f"  {missing}")

    required = {"tipo", "dominio", "estado", "confianza", "actualizado"}
    for stem in nodes:
        meta = note_cache[stem]["meta"]
        missing = required - set(meta.keys())
        if missing:
            warnings.append(
                f"Frontmatter incompleto en {stem}: faltan {', '.join(sorted(missing))}"
            )

        vigencia = meta.get("vigencia", "")
        superado_por = extract_note_target(meta.get("superado_por", ""))
        if vigencia == "superado" and not superado_por:
            warnings.append(
                f"Supersession incompleta en {stem}: `vigencia: superado` sin `superado_por`."
            )
        if superado_por and superado_por not in all_files:
            warnings.append(
                f"Supersession rota en {stem}: `superado_por` apunta a [[{superado_por}]] y no existe."
            )
        if superado_por and vigencia != "superado":
            warnings.append(
                f"Supersession inconsistente en {stem}: tiene `superado_por` pero `vigencia` no es `superado`."
            )

    graph = {
        "generated": "auto",
        "stats": {
            "nodes": len(nodes),
            "edges": len(edges),
            "broken_links": len(broken),
        },
        "nodes": list(nodes.values()),
        "edges": edges,
        "lineage": build_lineage(all_files, note_cache),
    }

    return graph, warnings


def main() -> None:
    strict = "--strict" in sys.argv
    graph, warnings = build_graph()

    GRAPH_OUTPUT.parent.mkdir(parents=True, exist_ok=True)
    GRAPH_OUTPUT.write_text(
        json.dumps(graph, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    stats = graph["stats"]
    print(
        f"graph.json: {stats['nodes']} nodos, {stats['edges']} aristas, "
        f"{stats['broken_links']} links rotos"
    )

    if warnings:
        print("\nLint warnings:")
        for warning in warnings:
            print(f"  {warning}")

    if strict and warnings:
        print("\n--strict: commit abortado por warnings.")
        sys.exit(1)

    sys.exit(0)


if __name__ == "__main__":
    main()
