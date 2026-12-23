# Copyright © 2026 Technology Matters
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published
# by the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program. If not, see https://www.gnu.org/licenses/.

import copy
import hashlib
import io
import json
import mimetypes
import pathlib
import posixpath
import re
import secrets
import uuid
import zipfile
from dataclasses import dataclass

import structlog
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.utils import timezone

from apps.shared_data.forms import DataEntryForm
from apps.shared_data.geojson_upload import upload_geojson_to_s3_precreate
from apps.shared_data.models import DataEntry, VisualizationConfig
from apps.shared_data.services import data_entry_upload_service, geojson_upload_service

from .forms import StoryMapForm
from .models import StoryMap
from .services import story_map_media_upload_service

logger = structlog.get_logger(__name__)

PACKAGE_FORMAT = "terraso-story-map-package"
FORMAT_VERSION = 1
MANIFEST_FILE = "manifest.json"
STORY_MAP_FILE = "story-map.json"
LAYER_FILE = "layer.json"
MEDIA_FOLDER = "media"
LAYERS_FOLDER = "layers"

MEDIA_TYPE_PREFIXES = ("image", "audio", "video")
LAYER_ENTRY_TRANSIENT_KEYS = (
    "geojsonSignedUrl",
    "signedUrl",
    "tilesetId",
    "mapboxTilesetId",
    "mapboxTilesetStatus",
    "geojson",
    "dataEntry",
    "slug",
    "readableId",
    "ownerType",
    "owner",
)


class PackageError(Exception):
    def __init__(self, code, message, **context):
        super().__init__(message)
        self.code = code
        self.message = message
        self.context = context


@dataclass(frozen=True)
class PackageLimits:
    max_package_bytes: int
    max_unpacked_bytes: int
    max_entries: int
    max_file_bytes: int
    max_json_bytes: int
    max_layers: int

    @classmethod
    def from_settings(cls):
        return cls(
            max_package_bytes=settings.STORY_MAP_PACKAGE_MAX_BYTES,
            max_unpacked_bytes=settings.STORY_MAP_PACKAGE_MAX_UNPACKED_BYTES,
            max_entries=settings.STORY_MAP_PACKAGE_MAX_ENTRIES,
            max_file_bytes=settings.MEDIA_UPLOAD_MAX_FILE_SIZE,
            max_json_bytes=settings.STORY_MAP_PACKAGE_MAX_JSON_BYTES,
            max_layers=settings.STORY_MAP_PACKAGE_MAX_LAYERS,
        )


def _sha256(content):
    return hashlib.sha256(content).hexdigest()


def _json_bytes(document):
    return (json.dumps(document, indent=2, ensure_ascii=False, sort_keys=True) + "\n").encode(
        "utf-8"
    )


def _safe_name(name, fallback):
    stem = re.sub(r"[^A-Za-z0-9._-]+", "-", pathlib.PurePosixPath(name or "").name).strip("-.")
    return stem[:80] or fallback


def _media_items(config):
    for chapter in config.get("chapters") or []:
        if not isinstance(chapter, dict):
            continue
        if isinstance(chapter.get("mediaItems"), list):
            items = chapter["mediaItems"]
        elif isinstance(chapter.get("media"), dict):
            items = [chapter["media"]]
        else:
            items = []
        for item in items:
            if isinstance(item, dict):
                yield item
    featured = config.get("featuredImage")
    if isinstance(featured, dict):
        yield featured


def _is_stored_media(item):
    kind = item.get("type")
    featured = kind is None
    return bool(item.get("url")) and (featured or str(kind).startswith(MEDIA_TYPE_PREFIXES))


def _transition_sections(config):
    for chapter in config.get("chapters") or []:
        if isinstance(chapter, dict):
            yield chapter
    if isinstance(config.get("titleTransition"), dict):
        yield config["titleTransition"]


def rename_layer_references(config, id_map):
    keys = sorted(id_map, key=len, reverse=True)

    def rename_layer_name(name):
        for key in keys:
            if name.startswith(f"{key}-"):
                return f"{id_map[key]}{name[len(key) :]}"
        return name

    for section in _transition_sections(config):
        if section.get("dataLayerConfigId") in id_map:
            section["dataLayerConfigId"] = id_map[section["dataLayerConfigId"]]
        for event in ("onChapterEnter", "onChapterExit"):
            for transition in section.get(event) or []:
                if isinstance(transition, dict) and isinstance(transition.get("layer"), str):
                    transition["layer"] = rename_layer_name(transition["layer"])


def referenced_layer_ids(config):
    return {
        section["dataLayerConfigId"]
        for section in _transition_sections(config)
        if section.get("dataLayerConfigId")
    }


def build_package(story_map, server=""):
    config = copy.deepcopy(story_map.configuration or {})
    files = {}

    media_paths = {}
    for item in _media_items(config):
        item.pop("signedUrl", None)
        if not _is_stored_media(item):
            continue
        source = item["url"]
        if source not in media_paths:
            try:
                with story_map_media_upload_service.get_file(source, "rb") as stored:
                    content = stored.read()
            except Exception as exc:
                raise PackageError(
                    "media_unavailable",
                    "A media file of this story map could not be read from storage.",
                    path=source,
                ) from exc
            extension = pathlib.PurePosixPath(item.get("filename") or "").suffix.lower()
            if not extension:
                extension = mimetypes.guess_extension(item.get("type") or "") or ""
            name = _safe_name(pathlib.PurePosixPath(item.get("filename") or "").stem, "media")
            media_paths[source] = f"{MEDIA_FOLDER}/{len(media_paths) + 1:03d}-{name}{extension}"
            files[media_paths[source]] = content
        item["url"] = media_paths[source]

    layers = {}
    id_map = {}
    layer_entries = config.get("dataLayers") or {}
    ordered_ids = sorted(layer_entries, key=str)
    visualizations = {
        str(vc.id): vc
        for vc in VisualizationConfig.objects.filter(
            id__in=[
                entry.get("id")
                for entry in layer_entries.values()
                if isinstance(entry, dict) and entry.get("id")
            ]
        ).select_related("data_entry")
    }
    exported_layers = {}
    for position, layer_key in enumerate(ordered_ids, start=1):
        entry = layer_entries[layer_key]
        vc = visualizations.get(str(entry.get("id"))) if isinstance(entry, dict) else None
        if vc is None or vc.data_entry.deleted_at is not None:
            raise PackageError(
                "layer_unavailable",
                "A map layer of this story map no longer has its data.",
                layer=str(layer_key),
            )
        data_entry = vc.data_entry
        try:
            with data_entry_upload_service.get_file(data_entry.s3_object_name, "rb") as stored:
                content = stored.read()
        except Exception as exc:
            raise PackageError(
                "layer_data_unavailable",
                "The data file of a map layer could not be read from storage.",
                layer=str(layer_key),
            ) from exc
        folder = f"{LAYERS_FOLDER}/{position:03d}"
        file_name = _safe_name(
            pathlib.PurePosixPath(data_entry.s3_object_name.replace(" ", "-")).name,
            f"data.{data_entry.resource_type or 'geojson'}",
        )
        data_path = f"{folder}/{file_name}"
        files[data_path] = content
        layer_document = {
            "key": str(layer_key),
            "title": vc.title,
            "description": vc.description,
            "configuration": vc.configuration or {},
            "data": {
                "path": data_path,
                "name": data_entry.name,
                "description": data_entry.description,
                "resourceType": data_entry.resource_type,
            },
        }
        files[f"{folder}/{LAYER_FILE}"] = _json_bytes(layer_document)
        id_map[str(layer_key)] = str(layer_key)
        exported = {
            key: value
            for key, value in entry.items()
            if key not in LAYER_ENTRY_TRANSIENT_KEYS and key != "id"
        }
        exported["id"] = str(layer_key)
        exported_layers[str(layer_key)] = exported
        layers[str(layer_key)] = folder
    if "dataLayers" in config:
        config["dataLayers"] = exported_layers

    files[STORY_MAP_FILE] = _json_bytes(config)
    manifest = {
        "format": PACKAGE_FORMAT,
        "formatVersion": FORMAT_VERSION,
        "exportedAt": timezone.now().isoformat(),
        "exportedBy": {
            "server": server,
            "terrasoVersion": settings.TERRASO_VERSION,
        },
        "storyMap": {
            "title": story_map.title,
            "published": bool(story_map.is_published),
            "configuration": STORY_MAP_FILE,
        },
        "layers": layers,
        "files": {
            path: {"sha256": _sha256(content), "size": len(content)}
            for path, content in sorted(files.items())
        },
    }
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(MANIFEST_FILE, _json_bytes(manifest))
        for path, content in sorted(files.items()):
            archive.writestr(path, content)
    return buffer.getvalue()


@dataclass
class ParsedPackage:
    manifest: dict
    config: dict
    files: dict
    layers: list


def _check_member_name(name):
    clean = posixpath.normpath(name)
    if (
        name != clean
        or name.startswith("/")
        or "\\" in name
        or clean.startswith("../")
        or clean == ".."
        or "\x00" in name
        or re.match(r"^[A-Za-z]:", name)
    ):
        raise PackageError(
            "unsafe_path", "The package holds a file with an unsafe path.", path=name
        )


def _read_archive(content, limits):
    if len(content) > limits.max_package_bytes:
        raise PackageError(
            "package_too_large",
            "The package is larger than this server accepts.",
            limit=limits.max_package_bytes,
        )
    try:
        archive = zipfile.ZipFile(io.BytesIO(content))
    except zipfile.BadZipFile as exc:
        raise PackageError("not_a_zip", "The uploaded file is not a zip package.") from exc
    with archive:
        infos = [info for info in archive.infolist() if not info.is_dir()]
        if len(infos) > limits.max_entries:
            raise PackageError(
                "too_many_files", "The package holds too many files.", limit=limits.max_entries
            )
        names = [info.filename for info in infos]
        if len(set(names)) != len(names):
            raise PackageError("duplicate_path", "The package lists the same path twice.")
        total = 0
        files = {}
        for info in infos:
            _check_member_name(info.filename)
            is_document = info.filename in (
                MANIFEST_FILE,
                STORY_MAP_FILE,
            ) or info.filename.endswith(f"/{LAYER_FILE}")
            cap = limits.max_json_bytes if is_document else limits.max_file_bytes
            if info.file_size > cap:
                raise PackageError(
                    "file_too_large",
                    "A file in the package is larger than this server accepts.",
                    path=info.filename,
                    limit=cap,
                )
            total += info.file_size
            if total > limits.max_unpacked_bytes:
                raise PackageError(
                    "package_too_large",
                    "The package is larger than this server accepts once unpacked.",
                    limit=limits.max_unpacked_bytes,
                )
            with archive.open(info) as member:
                data = member.read(cap + 1)
            if len(data) > cap:
                raise PackageError(
                    "file_too_large",
                    "A file in the package is larger than this server accepts.",
                    path=info.filename,
                    limit=cap,
                )
            files[info.filename] = data
        return files


def _load_json(files, path, code):
    try:
        document = json.loads(files[path].decode("utf-8"))
    except KeyError as exc:
        raise PackageError(code, f"The package has no {path}.", path=path) from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise PackageError("invalid_json", f"{path} is not valid JSON.", path=path) from exc
    if not isinstance(document, dict):
        raise PackageError("invalid_json", f"{path} must hold a JSON object.", path=path)
    return document


def _upgrade_manifest(manifest):
    version = manifest.get("formatVersion")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise PackageError("invalid_manifest", "The manifest has no valid formatVersion.")
    if version > FORMAT_VERSION:
        raise PackageError(
            "unsupported_version",
            "The package was made by a newer version of Terraso than this server reads.",
            formatVersion=version,
            supported=FORMAT_VERSION,
        )
    return manifest


def _validate_config(config):
    chapters = config.get("chapters")
    if not isinstance(chapters, list):
        raise PackageError("invalid_story_map", "The story map has no list of chapters.")
    for chapter in chapters:
        if not isinstance(chapter, dict):
            raise PackageError("invalid_story_map", "A chapter of the story map is invalid.")
        items = chapter.get("mediaItems")
        if "mediaItems" in chapter and not isinstance(items, list):
            raise PackageError("invalid_media_type", "A chapter's media is invalid.")
    for item in _media_items(config):
        kind = item.get("type")
        if kind is not None and not (
            isinstance(kind, str) and kind.startswith((*MEDIA_TYPE_PREFIXES, "embedded"))
        ):
            raise PackageError("invalid_media_type", "A media item has an unsupported type.")
    layers = config.get("dataLayers")
    if layers is not None and not isinstance(layers, dict):
        raise PackageError("invalid_story_map", "The story map's dataLayers must be an object.")


def parse_package(content, limits=None):
    limits = limits or PackageLimits.from_settings()
    files = _read_archive(content, limits)
    manifest = _load_json(files, MANIFEST_FILE, "missing_manifest")
    if manifest.get("format") != PACKAGE_FORMAT:
        raise PackageError("wrong_format", "This is not a Terraso story map package.")
    manifest = _upgrade_manifest(manifest)

    listed = manifest.get("files")
    if not isinstance(listed, dict):
        raise PackageError("invalid_manifest", "The manifest does not list the package's files.")
    for path, expected in listed.items():
        if path not in files:
            raise PackageError(
                "missing_file", "A file listed in the manifest is missing.", path=path
            )
        if not isinstance(expected, dict) or expected.get("sha256") != _sha256(files[path]):
            raise PackageError(
                "checksum_mismatch", "A file does not match its checksum.", path=path
            )
    unlisted = set(files) - set(listed) - {MANIFEST_FILE}
    if unlisted:
        raise PackageError(
            "unlisted_file",
            "The package holds a file the manifest does not list.",
            path=min(unlisted),
        )

    story_map_info = manifest.get("storyMap") or {}
    config = _load_json(
        files, story_map_info.get("configuration", STORY_MAP_FILE), "missing_story_map"
    )
    _validate_config(config)

    layer_folders = manifest.get("layers") or {}
    if not isinstance(layer_folders, dict):
        raise PackageError("invalid_manifest", "The manifest's layers must be an object.")
    if len(layer_folders) > limits.max_layers:
        raise PackageError(
            "too_many_layers", "The story map has too many map layers.", limit=limits.max_layers
        )
    config_layers = config.get("dataLayers") or {}
    layers = []
    for key, folder in layer_folders.items():
        if key not in config_layers:
            raise PackageError(
                "invalid_story_map", "A layer is not part of the story map.", layer=key
            )
        document = _load_json(files, f"{folder}/{LAYER_FILE}", "missing_layer")
        data = document.get("data") or {}
        data_path = data.get("path")
        if data_path not in files or not str(data_path).startswith(f"{folder}/"):
            raise PackageError("missing_file", "A layer's data file is missing.", layer=key)
        layers.append({**document, "key": key})
    missing = set(config_layers) - set(layer_folders)
    if missing:
        raise PackageError(
            "missing_layer",
            "A layer of the story map has no data in the package.",
            layer=min(missing),
        )
    unknown = referenced_layer_ids(config) - set(config_layers)
    if unknown:
        raise PackageError(
            "invalid_story_map",
            "A chapter uses a layer the story map does not define.",
            layer=min(unknown),
        )

    for item in _media_items(config):
        if _is_stored_media(item):
            path = item["url"]
            if path not in files or not path.startswith(f"{MEDIA_FOLDER}/"):
                raise PackageError("missing_file", "A media file is missing.", path=path)

    return ParsedPackage(manifest=manifest, config=config, files=files, layers=layers)


def _media_content(parsed, item):
    data = parsed.files[item["url"]]
    upload = ContentFile(data)
    upload.content_type = (
        item.get("type") or mimetypes.guess_type(item["url"])[0] or "application/octet-stream"
    )
    return upload


def import_package(content, user, title=None, publish=False, limits=None):
    parsed = parse_package(content, limits)
    config = copy.deepcopy(parsed.config)
    stored_media = []
    stored_geojson = []
    stored_entries = []
    try:
        with transaction.atomic():
            story_map_title = (
                title or parsed.manifest.get("storyMap", {}).get("title") or config.get("title")
            )
            story_map_title = (story_map_title or "Untitled").strip()[:128] or "Untitled"
            published_at = timezone.now() if publish else None
            form = StoryMapForm(
                data={
                    "title": story_map_title,
                    "configuration": json.dumps(config),
                    "created_by": user.pk,
                    "is_published": publish,
                    "published_at": published_at,
                }
            )
            if not form.is_valid():
                raise PackageError(
                    "invalid_story_map",
                    "The story map cannot be saved on this server.",
                    fields=sorted(form.errors),
                )
            story_map = StoryMap.objects.create(
                story_map_id=secrets.token_hex(4),
                created_by=user,
                title=story_map_title,
                is_published=publish,
                published_at=published_at,
                configuration={},
            )

            media_paths = {}
            for item in _media_items(config):
                if not _is_stored_media(item):
                    continue
                source = item["url"]
                if source not in media_paths:
                    media_paths[source] = story_map_media_upload_service.upload_file_get_path(
                        str(user.id), _media_content(parsed, item), file_name=uuid.uuid4()
                    )
                    stored_media.append(media_paths[source])
                item["url"] = media_paths[source]
                item.pop("contentId", None)

            id_map = {}
            new_layers = {}
            for layer in parsed.layers:
                entry, vc = _create_layer(
                    parsed, layer, story_map, user, stored_geojson, stored_entries
                )
                id_map[layer["key"]] = str(vc.id)
                template = config["dataLayers"][layer["key"]]
                new_layers[str(vc.id)] = {
                    **{
                        key: value
                        for key, value in template.items()
                        if key not in LAYER_ENTRY_TRANSIENT_KEYS
                    },
                    "id": str(vc.id),
                    "slug": vc.slug,
                    "readableId": vc.readable_id,
                }
            if "dataLayers" in config:
                config["dataLayers"] = new_layers
            rename_layer_references(config, id_map)

            story_map.configuration = config
            if publish:
                story_map.published_configuration = config
            story_map.save()
            return story_map
    except Exception:
        _discard_storage(stored_media, stored_geojson, stored_entries)
        raise


def _create_layer(parsed, layer, story_map, user, stored_geojson, stored_entries):
    data = layer["data"]
    path = data["path"]
    upload = SimpleUploadedFile(
        pathlib.PurePosixPath(path).name,
        parsed.files[path],
        content_type="application/octet-stream",
    )
    form = DataEntryForm(
        data={
            "name": (data.get("name") or layer.get("title") or layer["key"])[:128],
            "description": data.get("description") or "",
            "entry_type": DataEntry.ENTRY_TYPE_FILE,
            "created_by": user.pk,
        },
        files={"data_file": upload},
    )
    if not form.is_valid():
        raise PackageError(
            "invalid_layer_data",
            "A layer's data file is not accepted by this server.",
            layer=layer["key"],
            fields=sorted(form.errors),
        )
    data_entry = form.save()
    stored_entries.append(data_entry.s3_object_name)
    data_entry.shared_resources.create(target=story_map)

    configuration = layer.get("configuration") or {}
    vc_id = uuid.uuid4()
    try:
        s3_key = upload_geojson_to_s3_precreate(vc_id, data_entry, configuration)
    except (ValueError, ValidationError) as exc:
        raise PackageError(
            "invalid_layer_data",
            "A layer's data file holds no map data.",
            layer=layer["key"],
        ) from exc
    if s3_key:
        stored_geojson.append(s3_key)
    vc = VisualizationConfig(
        id=vc_id,
        title=(layer.get("title") or layer["key"])[:128],
        description=layer.get("description"),
        configuration=configuration,
        created_by=user,
        data_entry=data_entry,
        owner=story_map,
        geojson_s3_key=s3_key,
        readable_id=secrets.token_hex(4),
    )
    vc.save()
    return data_entry, vc


def _discard_storage(media, geojson, entries):
    for path in media:
        _discard(story_map_media_upload_service.delete_file, path)
    for path in geojson:
        _discard(geojson_upload_service.delete_file, path)
    for path in entries:
        _discard(data_entry_upload_service.delete_file, path)


def _discard(delete, path):
    try:
        delete(path)
    except Exception:
        logger.exception("Unable to remove a stored file after a failed import", path=path)
