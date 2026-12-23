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

import hashlib
import io
import json
import uuid
import zipfile

import pytest
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import InMemoryStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from mixer.backend.django import mixer

from apps.auth.services import JWTService
from apps.shared_data.models import DataEntry, VisualizationConfig
from apps.shared_data.services import data_entry_upload_service, geojson_upload_service
from apps.story_map import portable
from apps.story_map.models import StoryMap
from apps.story_map.services import story_map_media_upload_service

pytestmark = pytest.mark.django_db

PHOTO = b"\xff\xd8\xff\xe0 photo bytes"
COVER = b"\x89PNG cover bytes"
AUDIO = b"ID3 audio bytes"


def feature_collection(*names):
    return {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [-120.0 + index, 39.0]},
                "properties": {"name": name},
            }
            for index, name in enumerate(names)
        ],
    }


@pytest.fixture(autouse=True)
def memory_storage(monkeypatch):
    for service in (
        story_map_media_upload_service,
        data_entry_upload_service,
        geojson_upload_service,
    ):
        monkeypatch.setattr(service, "storage", InMemoryStorage(base_url="http://storage.test/"))
        monkeypatch.setattr(service, "base_url", "https://storage.test")


def store_layer(owner_user, story_map, title, names, configuration):
    data_path = f"{owner_user.id}/{title.replace(' ', '-')}.geojson"
    data_entry_upload_service.storage.save(
        data_path, ContentFile(json.dumps(feature_collection(*names)).encode())
    )
    data_entry = mixer.blend(
        DataEntry,
        name=title,
        description=f"{title} data",
        entry_type=DataEntry.ENTRY_TYPE_FILE,
        resource_type="geojson",
        url=f"{data_entry_upload_service.base_url}/{data_path}",
        size=100,
        created_by=owner_user,
    )
    data_entry.shared_resources.create(target=story_map)
    vc_id = uuid.uuid4()
    key = f"geojson/{vc_id}/{vc_id}.geojson"
    geojson_upload_service.storage.save(key, ContentFile(b"{}"))
    return VisualizationConfig.objects.create(
        id=vc_id,
        title=title,
        description=f"{title} layer",
        configuration=configuration,
        created_by=owner_user,
        data_entry=data_entry,
        owner=story_map,
        geojson_s3_key=key,
        readable_id=uuid.uuid4().hex[:8],
    )


def layer_entry(vc, color):
    return {
        "id": str(vc.id),
        "title": vc.title,
        "slug": vc.slug,
        "readableId": vc.readable_id,
        "geojsonSignedUrl": "http://storage.test/expiring",
        "ownerType": "StoryMapNode",
        "visualizeConfig": {"shape": "circle", "color": color, "size": 10, "opacity": 40},
    }


def transitions(vc, opacity):
    return [
        {"layer": f"{vc.id}-{kind}", "opacity": opacity, "duration": 0}
        for kind in ("markers", "polygons-fill", "polygons-outline")
    ]


@pytest.fixture
def source(users):
    owner = users[0]
    story_map = mixer.blend(
        StoryMap,
        created_by=owner,
        title="Round trip",
        is_published=True,
        configuration=None,
        story_map_id="abcd1234",
    )
    vcs = [
        store_layer(
            owner,
            story_map,
            f"Layer {index}",
            [f"point {index}-a", f"point {index}-b"],
            {"visualizeConfig": {"color": f"#00{index}000"}, "annotateConfig": {"dataPoints": []}},
        )
        for index in range(4)
    ]
    story_map_media_upload_service.storage.save(
        f"{owner.id}/story-map-media/$one", ContentFile(PHOTO)
    )
    story_map_media_upload_service.storage.save(
        f"{owner.id}/story-map-media/$two", ContentFile(AUDIO)
    )
    story_map_media_upload_service.storage.save(
        f"{owner.id}/story-map-media/$cover", ContentFile(COVER)
    )
    chapters = [
        {
            "id": "chapter-1",
            "title": "First",
            "description": [{"type": "paragraph", "children": [{"text": "Hello"}]}],
            "alignment": "left",
            "location": {"zoom": 4, "pitch": 10, "bearing": 20, "center": {"lng": -120, "lat": 39}},
            "dataLayerConfigId": str(vcs[0].id),
            "onChapterEnter": transitions(vcs[0], 1) + transitions(vcs[1], 0.5),
            "onChapterExit": transitions(vcs[0], 0) + transitions(vcs[1], 0),
            "mediaPresentation": "gallery",
            "mediaItems": [
                {
                    "id": "m1",
                    "type": "image/jpeg",
                    "filename": "photo.jpg",
                    "url": f"{owner.id}/story-map-media/$one",
                    "signedUrl": "http://storage.test/expiring",
                    "altText": "A photo",
                    "crop": {"position": {"x": 0.5, "y": 0.5}, "scale": 1},
                },
                {
                    "id": "m2",
                    "type": "audio/mpeg",
                    "url": f"{owner.id}/story-map-media/$two",
                },
                {"id": "m3", "type": "embedded", "source": "youtube", "url": "https://yt.test/v"},
            ],
        },
        {
            "id": "chapter-2",
            "title": "Second",
            "description": [],
            "alignment": "right",
            "location": {"zoom": 8, "pitch": 0, "bearing": 0, "center": {"lng": -121, "lat": 38}},
            "dataLayerConfigId": str(vcs[2].id),
            "onChapterEnter": transitions(vcs[2], 1)
            + transitions(vcs[3], 1)
            + transitions(vcs[0], 1),
            "onChapterExit": transitions(vcs[2], 0)
            + transitions(vcs[3], 0)
            + transitions(vcs[0], 0),
        },
    ]
    story_map.configuration = {
        "style": "mapbox://styles/mapbox/streets-v12",
        "themeId": "theme-3",
        "showMarkers": True,
        "use3dTerrain": False,
        "title": "Round trip",
        "subtitle": "A subtitle",
        "byline": "By someone",
        "featuredImage": {
            "url": f"{owner.id}/story-map-media/$cover",
            "signedUrl": "http://storage.test/expiring",
            "description": "cover",
        },
        "titleTransition": {
            "location": {"zoom": 2, "pitch": 0, "bearing": 0, "center": {"lng": 0, "lat": 0}},
            "dataLayerConfigId": str(vcs[1].id),
            "onChapterEnter": transitions(vcs[1], 1),
            "onChapterExit": transitions(vcs[1], 0),
        },
        "chapters": chapters,
        "dataLayers": {
            str(vc.id): layer_entry(vc, f"#00{index}000") for index, vc in enumerate(vcs)
        },
    }
    story_map.published_configuration = story_map.configuration
    story_map.save()
    return story_map, vcs


def client_for(user):
    return Client(HTTP_AUTHORIZATION=f"Bearer {JWTService().create_access_token(user)}")


def export(client, story_map):
    return client.get(reverse("story_map:export", kwargs={"story_map_id": story_map.id}))


def import_zip(client, content, **fields):
    upload = SimpleUploadedFile("package.zip", content, content_type="application/zip")
    return client.post(reverse("story_map:import"), data={"file": upload, **fields})


def package_files(content):
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def make_package(files, manifest_changes=None):
    manifest = {
        "format": portable.PACKAGE_FORMAT,
        "formatVersion": 1,
        "exportedAt": "2026-01-01T00:00:00+00:00",
        "exportedBy": {"server": "old.example", "terrasoVersion": "1.0"},
        "storyMap": {"title": "Handmade", "published": False, "configuration": "story-map.json"},
        "layers": {},
        "files": {
            path: {"sha256": hashlib.sha256(content).hexdigest(), "size": len(content)}
            for path, content in files.items()
        },
    }
    manifest.update(manifest_changes or {})
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("manifest.json", json.dumps(manifest))
        for path, content in files.items():
            archive.writestr(path, content)
    return buffer.getvalue()


def minimal_files(config=None):
    return {"story-map.json": json.dumps(config or {"title": "Handmade", "chapters": []}).encode()}


def storage_paths():
    return {
        service: sorted(_walk(service.storage))
        for service in (
            story_map_media_upload_service,
            data_entry_upload_service,
            geojson_upload_service,
        )
    }


def _walk(storage, path=""):
    directories, files = storage.listdir(path)
    for name in files:
        yield f"{path}/{name}".lstrip("/")
    for directory in directories:
        yield from _walk(storage, f"{path}/{directory}".lstrip("/"))


def test_export_package_is_self_contained(logged_client, source):
    story_map, vcs = source
    response = export(logged_client, story_map)

    assert response.status_code == 200
    assert response["Content-Type"] == "application/zip"
    assert "attachment" in response["Content-Disposition"]
    files = package_files(response.content)
    manifest = json.loads(files["manifest.json"])

    assert manifest["format"] == "terraso-story-map-package"
    assert manifest["formatVersion"] == 1
    assert manifest["exportedBy"]["terrasoVersion"] == settings.TERRASO_VERSION
    assert manifest["exportedAt"]
    assert manifest["exportedBy"]["server"]
    assert manifest["storyMap"]["published"] is True
    assert set(manifest["files"]) == set(files) - {"manifest.json"}
    assert len(manifest["layers"]) == 4

    config_text = files["story-map.json"].decode()
    config = json.loads(config_text)
    assert "storage.test" not in config_text
    assert "signedUrl" not in config_text
    assert "geojsonSignedUrl" not in config_text
    assert str(story_map.created_by.id) not in config_text
    assert config["featuredImage"]["url"].startswith("media/")
    assert files[config["featuredImage"]["url"]] == COVER
    media = config["chapters"][0]["mediaItems"]
    assert files[media[0]["url"]] == PHOTO
    assert files[media[1]["url"]] == AUDIO
    assert media[2]["url"] == "https://yt.test/v"
    for folder in manifest["layers"].values():
        layer = json.loads(files[f"{folder}/layer.json"])
        assert files[layer["data"]["path"]]
        assert layer["configuration"]["visualizeConfig"]["color"].startswith("#00")


def test_export_requires_edit_permission(source):
    story_map, _ = source
    assert export(client_for(mixer.blend("core.User")), story_map).status_code == 404


def test_export_requires_login(not_logged_in_client, source):
    story_map, _ = source
    assert export(not_logged_in_client, story_map).status_code == 401


def test_round_trip(logged_client, source, users):
    story_map, vcs = source
    package = export(logged_client, story_map).content

    importer = users[1]
    response = import_zip(client_for(importer), package)

    assert response.status_code == 201
    imported = StoryMap.objects.get(id=response.json()["id"])
    assert imported.id != story_map.id
    assert imported.created_by == importer
    assert imported.title == story_map.title
    assert imported.is_published is False
    assert imported.published_configuration is None
    assert imported.story_map_id != story_map.story_map_id

    new_vcs = list(VisualizationConfig.objects.filter(owner_object_id=imported.id))
    assert len(new_vcs) == 4
    assert {str(vc.id) for vc in new_vcs}.isdisjoint({str(vc.id) for vc in vcs})
    assert all(vc.created_by == importer for vc in new_vcs)
    assert all(vc.data_entry.created_by == importer for vc in new_vcs)
    assert all(vc.geojson_s3_key for vc in new_vcs)
    by_title = {vc.title: vc for vc in new_vcs}
    old_by_title = {vc.title: vc for vc in vcs}
    for title, new in by_title.items():
        old = old_by_title[title]
        assert new.configuration == old.configuration
        assert new.description == old.description
        old_data = data_entry_upload_service.storage.open(old.data_entry.s3_object_name).read()
        new_data = data_entry_upload_service.storage.open(new.data_entry.s3_object_name).read()
        assert new_data == old_data

    id_map = {str(old.id): str(by_title[old.title].id) for old in vcs}

    def renamed(text):
        for old, new in id_map.items():
            text = text.replace(old, new)
        return text

    original = json.loads(json.dumps(story_map.configuration))
    expected = json.loads(renamed(json.dumps(original)))
    result = json.loads(json.dumps(imported.configuration))

    for item in expected["chapters"][0]["mediaItems"][:2] + [expected["featuredImage"]]:
        item.pop("signedUrl", None)
        path = result_media_path(result, item)
        stored = story_map_media_upload_service.storage.open(path).read()
        assert stored == {"image/jpeg": PHOTO, "audio/mpeg": AUDIO, None: COVER}[item.get("type")]
        assert path.startswith(f"{importer.id}/story-map-media/")
        item["url"] = path
    expected["chapters"][0]["mediaItems"][2].pop("signedUrl", None)
    for entry in expected["dataLayers"].values():
        entry.pop("geojsonSignedUrl")
        entry.pop("ownerType")
        new = next(vc for vc in new_vcs if str(vc.id) == entry["id"])
        entry["slug"] = new.slug
        entry["readableId"] = new.readable_id

    result_without_urls = json.loads(json.dumps(result))
    for chapter in result_without_urls["chapters"]:
        for item in chapter.get("mediaItems", []):
            item.pop("signedUrl", None)
    result_without_urls["featuredImage"].pop("signedUrl", None)
    for entry in result_without_urls["dataLayers"].values():
        entry.pop("geojsonSignedUrl", None)
    assert result_without_urls == expected

    chapter = imported.configuration["chapters"][0]
    assert chapter["dataLayerConfigId"] == id_map[str(vcs[0].id)]
    assert [t["layer"] for t in chapter["onChapterEnter"]][:3] == [
        f"{id_map[str(vcs[0].id)]}-{kind}"
        for kind in ("markers", "polygons-fill", "polygons-outline")
    ]
    assert len(imported.configuration["chapters"][1]["onChapterEnter"]) == 9
    assert imported.configuration["titleTransition"]["dataLayerConfigId"] == id_map[str(vcs[1].id)]
    assert len(imported.configuration["chapters"][0]["mediaItems"]) == 3


def test_import_can_publish(logged_client, source):
    story_map, _ = source
    package = export(logged_client, story_map).content
    response = import_zip(logged_client, package, publish="true", title="Renamed")

    imported = StoryMap.objects.get(id=response.json()["id"])
    assert imported.title == "Renamed"
    assert imported.is_published is True
    assert imported.published_at is not None
    assert imported.published_configuration == imported.configuration


def test_import_reads_package_written_by_another_tool(logged_client, users):
    files = {
        "layers/one/data.geojson": json.dumps(feature_collection("a", "b")).encode(),
        "layers/one/layer.json": json.dumps(
            {
                "key": "dataset-one",
                "title": "One",
                "configuration": {"visualizeConfig": {"shape": "circle", "color": "#0288D1"}},
                "data": {"path": "layers/one/data.geojson", "resourceType": "geojson"},
            }
        ).encode(),
        "media/cover.jpg": PHOTO,
        "story-map.json": json.dumps(
            {
                "title": "Handmade",
                "chapters": [
                    {
                        "id": "planned-chapter-1",
                        "dataLayerConfigId": "dataset-one",
                        "onChapterEnter": [{"layer": "dataset-one-markers", "opacity": 1}],
                        "onChapterExit": [{"layer": "dataset-one-markers", "opacity": 0}],
                        "media": {"type": "image/jpeg", "url": "media/cover.jpg"},
                    }
                ],
                "dataLayers": {"dataset-one": {"id": "dataset-one", "title": "One"}},
            }
        ).encode(),
    }
    package = make_package(files, {"layers": {"dataset-one": "layers/one"}})

    response = import_zip(logged_client, package)

    assert response.status_code == 201
    imported = StoryMap.objects.get(id=response.json()["id"])
    vc = VisualizationConfig.objects.get(owner_object_id=imported.id)
    chapter = imported.configuration["chapters"][0]
    assert chapter["dataLayerConfigId"] == str(vc.id)
    assert chapter["onChapterEnter"][0]["layer"] == f"{vc.id}-markers"
    assert list(imported.configuration["dataLayers"]) == [str(vc.id)]
    assert story_map_media_upload_service.storage.open(chapter["media"]["url"]).read() == PHOTO


@pytest.mark.parametrize(
    ("content", "code"),
    [
        (b"not a zip", "not_a_zip"),
        (make_package({"story-map.json": b"{}"}, {"format": "something-else"}), "wrong_format"),
        (make_package(minimal_files(), {"formatVersion": 2}), "unsupported_version"),
        (make_package(minimal_files(), {"formatVersion": "1"}), "invalid_manifest"),
        (
            make_package(minimal_files(), {"files": {"story-map.json": {"sha256": "0"}}}),
            "checksum_mismatch",
        ),
        (make_package(minimal_files(), {"files": {"gone.json": {"sha256": "0"}}}), "missing_file"),
        (make_package({"story-map.json": b"[]"}), "invalid_json"),
        (make_package({"story-map.json": b"{not json"}), "invalid_json"),
        (make_package({"story-map.json": b"{}"}), "invalid_story_map"),
        (
            make_package(
                minimal_files({"chapters": [{"mediaItems": [{"type": "text/html", "url": "x"}]}]})
            ),
            "invalid_media_type",
        ),
        (
            make_package(
                minimal_files(
                    {"chapters": [{"media": {"type": "image/png", "url": "media/x.png"}}]}
                )
            ),
            "missing_file",
        ),
        (
            make_package(
                {**minimal_files(), "../escape.txt": b"x"},
            ),
            "unsafe_path",
        ),
        (
            make_package(
                minimal_files({"chapters": [{"dataLayerConfigId": "nope"}], "dataLayers": {}})
            ),
            "invalid_story_map",
        ),
        (
            make_package(minimal_files({"chapters": [], "dataLayers": {"a": {"id": "a"}}})),
            "missing_layer",
        ),
    ],
)
def test_import_rejects_invalid_packages(logged_client, content, code):
    before = StoryMap.objects.count()
    response = import_zip(logged_client, content)

    assert response.status_code == 400
    error = response.json()["errors"][0]["message"][0]
    assert error["code"] == code
    assert error["context"]["extra"]
    assert StoryMap.objects.count() == before


def test_import_ignores_files_the_manifest_does_not_list(logged_client):
    buffer = io.BytesIO()
    base = make_package(minimal_files())
    with zipfile.ZipFile(io.BytesIO(base)) as source_zip, zipfile.ZipFile(buffer, "w") as archive:
        for name in source_zip.namelist():
            archive.writestr(name, source_zip.read(name))
        archive.writestr("sources.json", b"not even json")
        archive.writestr("outputs/run.json", b"{}")
    before = storage_paths()

    response = import_zip(logged_client, buffer.getvalue())

    assert response.status_code == 201
    assert storage_paths() == before


def test_import_rejects_a_package_without_a_manifest(logged_client):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("story-map.json", b"{}")

    response = import_zip(logged_client, buffer.getvalue())

    assert response.status_code == 400
    assert response.json()["errors"][0]["message"][0]["code"] == "missing_manifest"


def test_import_enforces_size_limits(logged_client, settings):
    settings.STORY_MAP_PACKAGE_MAX_ENTRIES = 2
    package = make_package({**minimal_files(), "media/a.png": b"1", "media/b.png": b"2"})
    response = import_zip(logged_client, package)
    assert response.json()["errors"][0]["message"][0]["code"] == "too_many_files"

    settings.STORY_MAP_PACKAGE_MAX_ENTRIES = 500
    settings.MEDIA_UPLOAD_MAX_FILE_SIZE = 10
    package = make_package({**minimal_files(), "media/a.png": b"x" * 11})
    response = import_zip(logged_client, package)
    assert response.json()["errors"][0]["message"][0]["code"] == "file_too_large"

    settings.MEDIA_UPLOAD_MAX_FILE_SIZE = 50000000
    settings.STORY_MAP_PACKAGE_MAX_UNPACKED_BYTES = 20
    package = make_package({**minimal_files(), "media/a.png": b"x" * 30})
    response = import_zip(logged_client, package)
    assert response.json()["errors"][0]["message"][0]["code"] == "package_too_large"

    settings.STORY_MAP_PACKAGE_MAX_UNPACKED_BYTES = 400000000
    settings.STORY_MAP_PACKAGE_MAX_BYTES = 100
    response = import_zip(logged_client, package)
    assert response.status_code == 413


def test_import_requires_one_file(logged_client):
    response = logged_client.post(reverse("story_map:import"), data={})
    assert response.status_code == 400
    assert response.json()["errors"][0]["message"][0]["code"] == "file_required"


def test_import_requires_login(not_logged_in_client):
    assert import_zip(not_logged_in_client, make_package(minimal_files())).status_code == 401


def test_failed_import_leaves_nothing_behind(logged_client, users):
    good = {
        "layers/one/data.geojson": json.dumps(feature_collection("a")).encode(),
        "layers/one/layer.json": json.dumps(
            {"key": "one", "title": "One", "data": {"path": "layers/one/data.geojson"}}
        ).encode(),
        "layers/two/data.geojson": b"this is not geojson",
        "layers/two/layer.json": json.dumps(
            {"key": "two", "title": "Two", "data": {"path": "layers/two/data.geojson"}}
        ).encode(),
        "media/photo.jpg": PHOTO,
        "story-map.json": json.dumps(
            {
                "chapters": [{"media": {"type": "image/jpeg", "url": "media/photo.jpg"}}],
                "dataLayers": {"one": {"id": "one"}, "two": {"id": "two"}},
            }
        ).encode(),
    }
    package = make_package(good, {"layers": {"one": "layers/one", "two": "layers/two"}})
    before = storage_paths()

    response = import_zip(logged_client, package)

    assert response.status_code == 400
    assert response.json()["errors"][0]["message"][0]["code"] == "invalid_layer_data"
    assert StoryMap.objects.count() == 0
    assert DataEntry.objects.count() == 0
    assert VisualizationConfig.objects.count() == 0
    assert storage_paths() == before


def test_rename_layer_references_prefers_the_longest_matching_id():
    config = {
        "chapters": [
            {
                "dataLayerConfigId": "a",
                "onChapterEnter": [
                    {"layer": "a-markers"},
                    {"layer": "a--b-markers"},
                    {"layer": "other-markers"},
                ],
            }
        ]
    }

    portable.rename_layer_references(config, {"a": "ONE", "a--b": "TWO"})

    chapter = config["chapters"][0]
    assert chapter["dataLayerConfigId"] == "ONE"
    assert [t["layer"] for t in chapter["onChapterEnter"]] == [
        "ONE-markers",
        "TWO-markers",
        "other-markers",
    ]


def test_export_reports_a_layer_whose_data_is_gone(logged_client, source):
    story_map, vcs = source
    vcs[0].data_entry.delete()

    response = export(logged_client, story_map)

    assert response.status_code == 409
    assert response.json()["errors"][0]["message"][0]["code"] == "layer_unavailable"


def result_media_path(result, item):
    if item.get("type") is None:
        return result["featuredImage"]["url"]
    for chapter in result["chapters"]:
        for candidate in chapter.get("mediaItems", []):
            if candidate["id"] == item["id"]:
                return candidate["url"]
    raise AssertionError(item)
