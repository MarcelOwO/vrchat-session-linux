#!/usr/bin/env python3
"""Read and extract the supplied MSI without executing Windows installer actions.

Install extras: pip install '.[extract]'. Requires libarchive-c and system libarchive.
The destination must not exist. Original vendor files remain local research inputs.
"""
import argparse
import hashlib
import json
from pathlib import Path
import tempfile

def safe_component(value):
    if not value or value in {".", ".."} or any(c in value for c in "/\\\0"):
        raise ValueError(f"Unsafe MSI path component: {value!r}")
    return value

def extract(source, destination):
    import olefile
    import libarchive
    from pymsi.package import Package
    source, destination = Path(source).resolve(), Path(destination).resolve()
    destination.mkdir(parents=True, exist_ok=False)
    records, found = [], set()
    with Package(source) as package:
        directories = {r["Directory"]: r for r in package["Directory"]}
        components = {r["Component"]: r for r in package["Component"]}
        def directory(key, visited=()):
            if key in visited:
                raise ValueError("Cycle in MSI Directory table")
            row = directories[key]
            name = row["DefaultDir"].split(":")[0].split("|")[-1]
            parent = directory(row["Directory_Parent"], (*visited, key)) if row["Directory_Parent"] else Path()
            return parent if name == "." else parent / safe_component(name)
        files = {}
        for row in package["File"]:
            key = safe_component(row["File"])
            relative = directory(components[row["Component_"]]["Directory_"]) / safe_component(row["FileName"].split("|")[-1])
            if key in files or any(r["path"] == str(relative) for r in records):
                raise ValueError("Duplicate MSI file identifier or path")
            record = {"id": key, "path": str(relative), "size": row["FileSize"], "version": row["Version"]}
            records.append(record)
            files[key] = record
        if sum(r["size"] for r in records) > 4 * 1024**3:
            raise ValueError("Declared payload exceeds 4 GiB research limit")
        # Only embedded cabinets are supported. External payloads fail coverage below.
        with olefile.OleFileIO(source) as ole, tempfile.TemporaryDirectory(prefix="sranipal-msi-") as scratch:
            for index, stream in enumerate(ole.listdir()):
                with ole.openstream(stream) as content:
                    if content.read(4) != b"MSCF":
                        continue
                    cabinet = Path(scratch) / f"{index}.cab"
                    content.seek(0)
                    with cabinet.open("wb") as output:
                        while block := content.read(1024 * 1024):
                            output.write(block)
                with libarchive.file_reader(str(cabinet)) as archive:
                    for entry in archive:
                        key = entry.pathname
                        if key not in files or key in found or not entry.isfile:
                            raise ValueError(f"Unexpected/nonregular/duplicate cabinet member: {key!r}")
                        record = files[key]
                        target = destination / record["path"]
                        target.parent.mkdir(parents=True, exist_ok=True)
                        size, digest = 0, hashlib.sha256()
                        with target.open("xb") as output:
                            for block in entry.get_blocks():
                                size += len(block)
                                if size > record["size"]:
                                    raise ValueError(f"Oversized member: {key}")
                                output.write(block)
                                digest.update(block)
                        if size != record["size"]:
                            raise ValueError(f"Size mismatch: {key}")
                        record["sha256"] = digest.hexdigest()
                        found.add(key)
        if len(found) != len(files):
            raise ValueError(f"Incomplete extraction: {len(found)}/{len(files)} members")
        metadata = {k: list(package[k]) for k in ("Property", "CustomAction", "Registry", "Media") if k in package}
    with source.open("rb") as stream:
        # hashlib.file_digest is unavailable on Python 3.10.
        digest = hashlib.sha256()
        while block := stream.read(1024 * 1024):
            digest.update(block)
    manifest = {"source_name": source.name, "source_sha256": digest.hexdigest(),
                "file_count": len(records), "files": records, "installer_tables": metadata}
    (destination / "manifest.json").write_text(json.dumps(manifest, indent=2, default=str) + "\n")
    return manifest

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("msi", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    result = extract(args.msi, args.destination)
    print(json.dumps({k: result[k] for k in ("source_sha256", "file_count")}))

if __name__ == "__main__":
    main()
