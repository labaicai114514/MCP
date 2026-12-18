import pytest

from atlabel.contracts import (
    COLOR_NAMES,
    CONTRACT_VERSION,
    VEHICLE_NAMES,
    ContractError,
    format_label_line,
    objects_digest,
    parse_label_line,
    render_data_yaml,
    resolve_objects,
    validate_geometry,
)

# 上游 docs/dataset-format.md 的 18 列示例（颜色 0 红，车辆 5 前哨站）
DOC_CORNERS = [
    (0.493350, 0.345232, 2),
    (0.493089, 0.353181, 2),
    (0.508384, 0.353623, 2),
    (0.508471, 0.345461, 2),
]


def raw_obj(corners=None, color=0, vehicle=5, view_id=None):
    pts = corners or DOC_CORNERS
    obj = {
        "color_id": color,
        "vehicle_id": vehicle,
        "corners": [{"x": x, "y": y, "v": v} for x, y, v in pts],
    }
    if view_id is not None:
        obj["view_id"] = view_id
    return obj


def test_mappings_and_yaml_are_color_major_vehicle_minor():
    assert CONTRACT_VERSION == "armor-ulm-18col@9559111"
    assert COLOR_NAMES == {0: "red", 1: "blue", 2: "gray"}
    assert VEHICLE_NAMES[6] == "base"
    import yaml

    doc = yaml.safe_load(render_data_yaml())
    assert doc["nc"] == 21 and doc["nc_vehicle"] == 7 and doc["nc_color"] == 3
    assert doc["kpt_shape"] == [4, 3]
    assert doc["flip_idx"] == [1, 0, 3, 2]
    assert doc["names"][0] == "red_sentry"
    assert doc["names"][7] == "blue_sentry"
    assert doc["names"][20] == "gray_base"
    assert doc["vehicle_names"][5] == "outpost"


def test_format_line_has_18_columns_and_box_is_corner_aabb():
    (obj,) = resolve_objects([raw_obj()], {})
    line = format_label_line(obj)
    t = line.split()
    assert len(t) == 18
    assert t[0] == "0" and t[1] == "5"
    # bbox: x [0.493089, 0.508471], y [0.345232, 0.353623]
    assert t[2:6] == ["0.500780", "0.349428", "0.015382", "0.008391"]
    assert t[6:9] == ["0.493350", "0.345232", "2"]
    assert t[15:18] == ["0.508471", "0.345461", "2"]
    back = parse_label_line(line)
    assert back.bbox == obj.bbox
    assert round(back.corners[0].x, 6) == 0.493350


def test_view_id_maps_local_coordinates_back_to_full_image():
    (obj,) = resolve_objects(
        [raw_obj(corners=[(0.1, 0.2, 2), (0.1, 0.8, 2), (0.9, 0.8, 2), (0.9, 0.2, 2)], view_id="v1")],
        {"v1": (0.4, 0.2, 0.6, 0.4)},
    )
    assert obj.corners[0].x == pytest.approx(0.42)
    assert obj.corners[0].y == pytest.approx(0.24)
    assert obj.corners[2].x == pytest.approx(0.58)
    assert obj.corners[2].y == pytest.approx(0.36)


def test_unknown_view_id_and_out_of_range_are_object_invalid():
    with pytest.raises(ContractError) as e:
        resolve_objects([raw_obj(view_id="missing")], {})
    assert e.value.code == "OBJECT_INVALID"
    bad = raw_obj()
    bad["corners"][0]["x"] = 1.2
    with pytest.raises(ContractError) as e2:
        resolve_objects([bad], {})
    assert e2.value.code == "OBJECT_INVALID"


def test_reversed_corner_order_is_geometry_invalid_but_convex_is_ok():
    (obj,) = resolve_objects([raw_obj()], {})
    errs, warns = validate_geometry([obj], 1280, 1024)
    assert errs == []
    assert warns == []
    rev = raw_obj(corners=[DOC_CORNERS[0], DOC_CORNERS[3], DOC_CORNERS[2], DOC_CORNERS[1]])
    (bad,) = resolve_objects([rev], {})
    errs, _ = validate_geometry([bad], 1280, 1024)
    assert [e["code"] for e in errs] == ["GEOMETRY_INVALID"]


def test_duplicate_object_is_rejected_and_small_or_tall_object_warns():
    (obj,) = resolve_objects([raw_obj()], {})
    errs, _ = validate_geometry([obj, obj], 1280, 1024)
    assert "DUPLICATE_OBJECT" in [e["code"] for e in errs]

    tiny = [(0.5000, 0.5000, 1), (0.5000, 0.5005, 0), (0.5004, 0.5005, 0), (0.5004, 0.5000, 2)]
    (t,) = resolve_objects([raw_obj(corners=tiny)], {})
    errs, warns = validate_geometry([t], 1280, 1024)
    assert errs == []
    codes = {w["code"] for w in warns}
    assert {"OBJECT_TOO_SMALL", "FEW_VISIBLE_CORNERS", "CORNER_ORDER_AMBIGUOUS"} <= codes

    tall = [(0.45, 0.45, 2), (0.45, 0.55, 2), (0.47, 0.55, 2), (0.47, 0.45, 2)]
    (h,) = resolve_objects([raw_obj(corners=tall)], {})
    errs, warns = validate_geometry([h], 1280, 1024)
    assert errs == []
    assert "EDGE_PAIRING_SUSPECT" in {w["code"] for w in warns}


def test_parse_label_line_rejects_bad_columns_ranges_and_v():
    good = "0 5 0.500780 0.349428 0.015382 0.008391 0.493350 0.345232 2 0.493089 0.353181 2 0.508384 0.353623 2 0.508471 0.345461 2"
    assert parse_label_line(good).label_ascii == "red-outpost"
    tokens = good.split()
    # 上游会静默跳过的少于 6 列、合并后撞号的 color=0/vehicle=7、非法 v，都必须显式拒绝
    cases = [
        (" ".join(tokens[:5]), "LINE_INVALID"),
        (" ".join(["0", "7", *tokens[2:]]), "OBJECT_INVALID"),
        (" ".join([*tokens[:8], "3", *tokens[9:]]), "OBJECT_INVALID"),
    ]
    for bad, code in cases:
        with pytest.raises(ContractError) as err:
            parse_label_line(bad)
        assert err.value.code == code


def test_digest_is_stable_across_view_id_and_bbox_but_changes_on_corner():
    a = resolve_objects([raw_obj()], {})[0]
    b = resolve_objects([raw_obj(view_id="v1")], {"v1": (0.0, 0.0, 1.0, 1.0)})[0]
    assert objects_digest([a]) == objects_digest([b])
    changed = raw_obj(corners=[DOC_CORNERS[0], DOC_CORNERS[1], DOC_CORNERS[2], (0.508471, 0.345500, 2)])
    c = resolve_objects([changed], {})[0]
    assert objects_digest([a]) != objects_digest([c])
