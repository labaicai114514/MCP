from __future__ import annotations

from pathlib import Path

import pytest

from atlabel import workflow
from atlabel.api import create_app

from helpers import box_object, ingest_named, rows, running_server, view_all

playwright_sync = pytest.importorskip("playwright.sync_api")
sync_playwright = playwright_sync.sync_playwright

pytestmark = pytest.mark.e2e

ARTIFACTS = Path(__file__).resolve().parents[1] / "test-artifacts" / "e2e"


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        try:
            instance = p.chromium.launch()
        except Exception as exc:  # pragma: no cover
            pytest.skip("chromium is not installed; run 'playwright install chromium' first: " + str(exc))
        try:
            yield instance
        finally:
            instance.close()


def make_pending(project, tmp_path, name, w=800, h=600, color=(200, 40, 40), objects=None, notes=None,
                 v=(2, 2, 2, 2), color_id=0, vehicle=5):
    ids = ingest_named(project, tmp_path, {name: (w, h, color)})
    item_id = ids[name]
    claim = workflow.claim_items(project, kind="first", limit=1)["claims"][0]
    assert claim["item_id"] == item_id
    claim_id = claim["claim_id"]
    objs = objects if objects is not None else [box_object(0.2, 0.2, 0.6, 0.5, color=color_id, vehicle=vehicle, v=v)]
    view_all(project, item_id, claim_id)
    workflow.preview_annotation(project, item_id, claim_id, objs)
    res = workflow.submit_annotation(project, item_id, claim_id, 0, "sub-" + item_id, objs, notes=notes)
    assert res["ok"] is True
    return item_id


def resubmit_rework(project, item_id, objects, notes=None):
    claim = workflow.claim_items(project, kind="rework", limit=1)["claims"][0]
    assert claim["item_id"] == item_id and claim["task_type"] == "rework"
    claim_id = claim["claim_id"]
    view_all(project, item_id, claim_id)
    workflow.preview_annotation(project, item_id, claim_id, objects)
    current = workflow.get_item(project, item_id)["item"]["current_revision"]
    res = workflow.submit_annotation(project, item_id, claim_id, current, "rework-" + claim_id, objects, notes=notes)
    assert res["ok"] is True
    return res


def wait_detail(page, item_id):
    page.wait_for_function("(id) => document.querySelector('#detail').dataset.itemId === id", arg=item_id)


def wait_image_for(page, item_id, width, height):
    page.wait_for_function(
        "(spec) => { const img = document.querySelector('#picture'); return !!img && img.src.indexOf(spec.id) >= 0"
        " && img.complete && img.naturalWidth === spec.w && img.naturalHeight === spec.h; }",
        arg={"id": item_id, "w": width, "h": height},
    )


def wait_item_list(page, ids):
    page.wait_for_function(
        "(ids) => { const got = Array.from(document.querySelectorAll('#item-list .item')).map((n) => n.getAttribute('data-item-id')); "
        "return got.length === ids.length && ids.every((id) => got.indexOf(id) >= 0); }",
        arg=list(ids),
    )


@pytest.mark.e2e
def test_page_renders_readonly_overlay_and_has_no_editing_controls(project, tmp_path, browser):
    item_pending = make_pending(project, tmp_path, "pending_red.jpg", 800, 600, (200, 40, 40), color_id=0, vehicle=5)
    item_accepted = make_pending(project, tmp_path, "accepted_blue.jpg", 800, 600, (40, 200, 40), color_id=1, vehicle=1)
    workflow.review_item(project, item_accepted, "accepted", reviewer="tester", expected_revision=1)
    item_discarded = make_pending(project, tmp_path, "discard_gray.jpg", 640, 480, (40, 40, 200), color_id=2, vehicle=6)
    workflow.review_item(project, item_discarded, "rejected", reason_code="IMAGE_UNUSABLE", sub_reasons=["NO_ARMOR"], note="无装甲板", reviewer="tester")
    c = workflow.claim_items(project, kind="rework", limit=1)["claims"][0]
    assert c["item_id"] == item_discarded
    view_all(project, item_discarded, c["claim_id"])
    workflow.confirm_discard(project, item_discarded, c["claim_id"], "NO_ARMOR", note="确认无装甲板")
    item_parked = make_pending(project, tmp_path, "parked_one.jpg", 480, 360, (200, 40, 200))
    for round_no in (1, 2, 3):
        workflow.review_item(project, item_parked, "rejected", reason_code="COLOR_ERROR", note="第%d次驳回" % round_no, reviewer="tester")
        if round_no < 3:
            resubmit_rework(project, item_parked, [box_object(0.25, 0.25, 0.62, 0.52, color=1)])
    assert rows(project, "SELECT status FROM items WHERE item_id = ?", item_parked)[0]["status"] == "parked"

    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    app = create_app(project, mount_mcp=False)
    with running_server(app) as base_url:
        context = browser.new_context(viewport={"width": 1440, "height": 900})
        page = context.new_page()
        page_errors = []
        page.on("pageerror", lambda exc: page_errors.append(str(exc)))
        page.goto(base_url + "/", wait_until="load")
        page.wait_for_selector("#detail:not([hidden])")
        wait_image_for(page, item_pending, 800, 600)
        assert page.get_attribute("#detail", "data-item-id") == item_pending

        assert page.locator("#overlay").is_visible()
        assert page.locator("#overlay .obj").count() == 1
        assert page.locator("#overlay .obj-box").count() == 1
        assert page.locator("#overlay .corner").count() == 4
        assert page.locator("#overlay .corner[data-v='2']").count() == 4
        assert sorted(page.locator("#overlay .corner-tag").all_text_contents()) == ["LB", "LT", "RB", "RT"]
        assert "红·前哨站" in page.locator("#overlay .obj-label").text_content()
        assert "红·前哨站" in page.locator("#object-list").inner_text()
        assert page.locator("#object-list .obj-v").inner_text().strip() == "v: 2,2,2,2"

        assert page.locator("input[type=file]").count() == 0
        assert page.locator("[contenteditable=true]").count() == 0
        assert page.locator("[draggable=true]").count() == 0
        assert page.locator("a").count() == 0
        words = " | ".join(page.locator("button, h1, h2, label").all_inner_texts())
        for word in ("上传", "下载", "删除", "导出", "新建项目", "保存标注", "改标签"):
            assert word not in words

        page.screenshot(path=str(ARTIFACTS / "review_desktop_1440.png"))

        page.click("#toggle-original")
        assert page.locator("#overlay").is_hidden()
        assert page.get_attribute("#toggle-original", "aria-pressed") == "true"
        page.click("#toggle-overlay")
        assert page.locator("#overlay").is_visible()

        assert page.get_attribute("#stage", "data-zoom") == "fit"
        fit_box = page.locator("#picture").bounding_box()
        assert fit_box is not None and fit_box["width"] < 800
        page.click("#zoom-actual")
        assert page.get_attribute("#stage", "data-zoom") == "actual"
        actual_box = page.locator("#picture").bounding_box()
        assert actual_box is not None and abs(actual_box["width"] - 800) < 1.5 and abs(actual_box["height"] - 600) < 1.5
        overlay_box = page.locator("#overlay").bounding_box()
        assert overlay_box is not None
        assert abs(overlay_box["x"] - actual_box["x"]) < 1.5 and abs(overlay_box["y"] - actual_box["y"]) < 1.5
        assert abs(overlay_box["width"] - actual_box["width"]) < 1.5 and abs(overlay_box["height"] - actual_box["height"]) < 1.5
        page.click("#zoom-fit")
        assert page.get_attribute("#stage", "data-zoom") == "fit"
        page.click("#picture")
        assert page.get_attribute("#stage", "data-zoom") == "actual"
        page.click("#picture")
        assert page.get_attribute("#stage", "data-zoom") == "fit"

        page.click("[data-status='accepted']")
        wait_detail(page, item_accepted)
        wait_image_for(page, item_accepted, 800, 600)
        assert page.locator("#readonly-note").is_visible()
        assert "已通过" in page.locator("#readonly-note").inner_text()
        assert page.locator("#actions").is_hidden()
        assert page.locator("#reject-panel").is_hidden()
        assert "蓝·一号" in page.locator("#overlay .obj-label").text_content()
        assert page.locator("#overlay .obj").first.get_attribute("data-color") == "1"

        page.click("[data-status='discarded']")
        wait_detail(page, item_discarded)
        wait_image_for(page, item_discarded, 640, 480)
        assert "已丢弃" in page.locator("#readonly-note").inner_text()
        assert page.locator("#actions").is_hidden()
        meta_text = page.locator("#item-meta").inner_text()
        assert "无装甲板" in meta_text and "确认无装甲板" in meta_text
        assert "灰·基地" in page.locator("#overlay .obj-label").text_content()

        page.click("[data-status='parked']")
        wait_detail(page, item_parked)
        assert "已停放" in page.locator("#readonly-note").inner_text()
        assert page.locator("#actions").is_hidden()
        assert page.locator("#item-list .item").count() == 1

        page.set_viewport_size({"width": 820, "height": 1000})
        page.wait_for_timeout(200)
        overflow = page.evaluate("() => document.documentElement.scrollWidth - window.innerWidth")
        assert overflow <= 1
        page.screenshot(path=str(ARTIFACTS / "review_narrow_820.png"))
        assert page_errors == []
        context.close()


@pytest.mark.e2e
def test_review_accept_reject_keyboard_doubleclick_and_conflict(project, tmp_path, browser):
    item_b = make_pending(project, tmp_path, "b_rework.jpg", 800, 600, (40, 200, 40))
    workflow.review_item(project, item_b, "rejected", reason_code="BOX_CORNER_ERROR", note="左上角点偏外", reviewer="tester")
    resubmit_rework(project, item_b, [box_object(0.25, 0.25, 0.6, 0.5)], notes="已按驳回原因修正角点")
    item_a = make_pending(project, tmp_path, "a_first.jpg", 800, 600, (200, 40, 40))
    item_g = make_pending(project, tmp_path, "g_double.jpg", 640, 480, (90, 90, 90))
    item_h = make_pending(project, tmp_path, "h_conflict.jpg", 640, 480, (120, 60, 30))

    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    app = create_app(project, mount_mcp=False)
    with running_server(app) as base_url:
        context = browser.new_context(viewport={"width": 1440, "height": 900})
        page = context.new_page()
        page.add_init_script("try { localStorage.setItem('atlabel.reviewer', 'e2e-reviewer'); } catch (e) {}")
        page.goto(base_url + "/", wait_until="load")
        page.wait_for_selector("#item-list .item")
        page.wait_for_selector("#detail:not([hidden])")

        first = page.locator("#item-list .item").first
        assert first.get_attribute("data-item-id") == item_b
        assert "二次审查" in first.locator(".badge-rework").inner_text()
        wait_detail(page, item_b)
        wait_image_for(page, item_b, 800, 600)
        assert page.locator("#revision-title").inner_text().strip() == "第 2 次提交"
        assert page.locator("#revision-badge").is_visible()
        assert page.locator("#last-rejection").is_visible()
        last_rejection = page.locator("#last-rejection").inner_text()
        assert "角点/框不准" in last_rejection and "左上角点偏外" in last_rejection and "tester" in last_rejection
        assert page.locator("#agent-notes").inner_text().strip() == "已按驳回原因修正角点"
        assert page.locator("#reviewer").input_value() == "e2e-reviewer"
        page.screenshot(path=str(ARTIFACTS / "review_rework_desktop.png"))

        page.keyboard.press("a")
        page.wait_for_function("(id) => { const d = document.querySelector('#detail'); return d.dataset.itemId && d.dataset.itemId !== id; }", arg=item_b)
        row_b = rows(project, "SELECT status, accepted_revision FROM items WHERE item_id = ?", item_b)[0]
        assert row_b["status"] == "accepted" and row_b["accepted_revision"] == 2
        reviews_b = rows(project, "SELECT decision, reason_code, reviewer FROM reviews WHERE item_id = ? ORDER BY id", item_b)
        assert reviews_b[-1] == {"decision": "accepted", "reason_code": None, "reviewer": "e2e-reviewer"}
        assert page.locator("#last-rejection").is_hidden()
        assert page.locator("#revision-badge").is_hidden()

        page.click("#item-list .item[data-item-id='" + item_a + "']")
        wait_detail(page, item_a)
        wait_image_for(page, item_a, 800, 600)
        assert page.locator("#actions").is_visible()
        assert page.locator("#last-rejection").is_hidden()

        page.click("#btn-reject")
        assert page.locator("#reject-panel").is_visible()
        assert page.locator("#btn-reject-submit").is_disabled()
        assert page.locator("#reason-list .reason-btn").count() == 7
        assert page.locator("#sub-reasons").is_hidden()

        # 焦点在备注框时按 Esc 关闭面板后必须失焦，下一次单键 r 立即重新打开面板
        page.fill("#reject-note", "临时备注")
        assert page.evaluate("() => document.activeElement && document.activeElement.id") == "reject-note"
        page.keyboard.press("Escape")
        assert page.locator("#reject-panel").is_hidden()
        page.keyboard.press("r")
        page.wait_for_selector("#reject-panel:not([hidden])")
        assert page.locator("#reject-panel").is_visible()
        assert page.locator("#reject-note").input_value() == ""

        page.click("[data-reason='IMAGE_UNUSABLE']")
        assert page.locator("#sub-reasons").is_visible()
        assert page.locator("#sub-reasons .chip").count() == 4
        page.click("[data-sub-reason='DUPLICATE']")
        assert page.get_attribute("[data-sub-reason='DUPLICATE']", "aria-pressed") == "true"
        assert page.locator("#btn-reject-submit").is_enabled()

        page.click("[data-reason='BOX_CORNER_ERROR']")
        assert page.locator("#sub-reasons").is_hidden()
        assert page.locator("#sub-reasons .chip[aria-pressed='true']").count() == 0

        page.fill("#reject-note", "角点偏了")
        page.screenshot(path=str(ARTIFACTS / "review_reject_panel.png"))
        page.click("#btn-reject-submit")
        page.wait_for_function("(id) => { const d = document.querySelector('#detail'); return d.dataset.itemId && d.dataset.itemId !== id; }", arg=item_a)
        row_a = rows(project, "SELECT status, rejection_count FROM items WHERE item_id = ?", item_a)[0]
        assert row_a["status"] == "rework" and row_a["rejection_count"] == 1
        reviews_a = rows(project, "SELECT decision, reason_code, note, reviewer FROM reviews WHERE item_id = ? ORDER BY id", item_a)
        assert reviews_a == [{"decision": "rejected", "reason_code": "BOX_CORNER_ERROR", "note": "角点偏了", "reviewer": "e2e-reviewer"}]

        page.click("#item-list .item[data-item-id='" + item_g + "']")
        wait_detail(page, item_g)
        wait_image_for(page, item_g, 640, 480)
        page.evaluate("() => { const b = document.querySelector('#btn-accept'); b.click(); b.click(); }")
        page.wait_for_function("(id) => { const d = document.querySelector('#detail'); return d.dataset.itemId && d.dataset.itemId !== id; }", arg=item_g)
        reviews_g = rows(project, "SELECT decision, reviewer FROM reviews WHERE item_id = ?", item_g)
        assert reviews_g == [{"decision": "accepted", "reviewer": "e2e-reviewer"}]
        assert rows(project, "SELECT status FROM items WHERE item_id = ?", item_g)[0]["status"] == "accepted"

        page.click("#item-list .item[data-item-id='" + item_h + "']")
        wait_detail(page, item_h)
        wait_image_for(page, item_h, 640, 480)
        workflow.review_item(project, item_h, "accepted", reviewer="other-reviewer", expected_revision=1)
        page.click("#btn-accept")
        page.wait_for_selector("#toast:not([hidden])")
        page.wait_for_function("() => document.querySelector('#toast').textContent.indexOf('已被处理') >= 0")
        assert page.locator("#toast").is_visible()
        page.wait_for_function("() => document.querySelector('#detail').hidden === true")
        page.wait_for_function("() => document.querySelector('#empty-state').hidden === false")
        assert page.locator("#empty-state").is_visible()
        assert page.locator("#panel-empty").is_visible()
        assert page.locator("#stage").is_hidden()
        reviews_h = rows(project, "SELECT decision, reviewer FROM reviews WHERE item_id = ?", item_h)
        assert reviews_h == [{"decision": "accepted", "reviewer": "other-reviewer"}]
        page.screenshot(path=str(ARTIFACTS / "review_empty_after_conflict.png"))
        context.close()


@pytest.mark.e2e
def test_queue_filters_counts_warnings_and_empty_target(project, tmp_path, browser):
    item_rework = make_pending(project, tmp_path, "rework_one.jpg", 800, 600, (180, 60, 60))
    workflow.review_item(project, item_rework, "rejected", reason_code="VEHICLE_ERROR", note="车型错", reviewer="tester")
    item_warn = make_pending(project, tmp_path, "warn_lowres.jpg", 400, 300, (60, 180, 60), v=(2, 0, 0, 2))
    item_empty = make_pending(project, tmp_path, "empty_target.jpg", 640, 480, (60, 60, 180), objects=[])
    item_normal = make_pending(project, tmp_path, "normal_one.jpg", 800, 600, (180, 180, 60))

    app = create_app(project, mount_mcp=False)
    with running_server(app) as base_url:
        context = browser.new_context(viewport={"width": 1440, "height": 900})
        page = context.new_page()
        page.goto(base_url + "/", wait_until="load")
        wait_item_list(page, [item_warn, item_empty, item_normal])
        page.wait_for_selector("#detail:not([hidden])")

        assert page.locator("[data-count-for='pending_review']").inner_text().strip() == "3"
        assert page.locator("[data-count-for='rework']").inner_text().strip() == "1"
        assert page.locator("[data-count-for='accepted']").inner_text().strip() == "0"
        listed = [n.get_attribute("data-item-id") for n in page.locator("#item-list .item").all()]
        assert set(listed) == {item_warn, item_empty, item_normal}

        page.select_option("#filter-round", "rework")
        page.wait_for_selector("#empty-state:not([hidden])")
        assert page.locator("#item-list .item").count() == 0
        assert page.locator("#detail").is_hidden()
        assert page.locator("#panel-empty").is_visible()
        assert page.locator("#stage").is_hidden()

        page.select_option("#filter-round", "")
        wait_item_list(page, [item_warn, item_empty, item_normal])

        page.check("#filter-warnings")
        wait_item_list(page, [item_warn])
        only = page.locator("#item-list .item").first
        assert only.get_attribute("data-item-id") == item_warn
        assert "告警 2" in only.inner_text()
        wait_detail(page, item_warn)
        wait_image_for(page, item_warn, 400, 300)
        assert page.locator("#warnings-block").is_visible()
        assert "FEW_VISIBLE_CORNERS" in page.locator("#warnings").inner_text()
        assert page.locator("#overlay .corner[data-v='0']").count() == 2
        assert page.locator("#overlay .corner[data-v='2']").count() == 2

        page.uncheck("#filter-warnings")
        page.check("#filter-empty")
        wait_item_list(page, [item_empty])
        assert page.locator("#item-list .item").first.get_attribute("data-item-id") == item_empty
        assert "空目标" in page.locator("#item-list .item").first.inner_text()
        wait_detail(page, item_empty)
        assert "空目标" in page.locator("#object-list").inner_text()
        assert page.locator("#overlay .obj").count() == 0

        page.uncheck("#filter-empty")
        page.select_option("#filter-flag", "LOW_RES")
        wait_item_list(page, [item_warn])
        assert page.locator("#item-list .item").first.get_attribute("data-item-id") == item_warn
        page.select_option("#filter-flag", "")
        wait_item_list(page, [item_warn, item_empty, item_normal])

        page.fill("#filter-source", "empty_target")
        page.press("#filter-source", "Enter")
        wait_item_list(page, [item_empty])
        assert page.locator("#item-list .item").first.get_attribute("data-item-id") == item_empty
        page.fill("#filter-source", "")
        page.press("#filter-source", "Enter")
        wait_item_list(page, [item_warn, item_empty, item_normal])

        page.click("[data-status='rework']")
        wait_detail(page, item_rework)
        assert page.locator("#item-list .item").count() == 1
        assert "二次审查" in page.locator("#item-list .item").first.inner_text()
        assert page.locator("#readonly-note").is_visible()
        assert page.locator("#actions").is_hidden()
        assert "待返工" in page.locator("#readonly-note").inner_text()

        page.click("[data-status='pending_review']")
        wait_item_list(page, [item_warn, item_empty, item_normal])
        page.wait_for_selector("#actions:not([hidden])")
        assert page.locator("#actions").is_visible()
        context.close()


@pytest.mark.e2e
def test_overlay_visual_sizes_stay_constant_for_4k_item(project, tmp_path, browser):
    item_4k = make_pending(project, tmp_path, "huge_4k.jpg", 3840, 2160, (200, 40, 40), color_id=0, vehicle=5)
    ARTIFACTS.mkdir(parents=True, exist_ok=True)
    app = create_app(project, mount_mcp=False)
    with running_server(app) as base_url:
        context = browser.new_context(viewport={"width": 1440, "height": 900})
        try:
            page = context.new_page()
            page_errors = []
            page.on("pageerror", lambda exc: page_errors.append(str(exc)))
            page.goto(base_url + "/", wait_until="load")
            wait_detail(page, item_4k)
            wait_image_for(page, item_4k, 3840, 2160)
            assert page.get_attribute("#stage", "data-zoom") == "fit"
            fit_pic = page.locator("#picture").bounding_box()
            assert fit_pic is not None and fit_pic["width"] < 1000

            measure_js = (
                "() => { const label = document.querySelector('#overlay .obj-label').getBoundingClientRect();"
                " const corner = document.querySelector('#overlay .corner').getBoundingClientRect();"
                " const pic = document.querySelector('#picture').getBoundingClientRect();"
                " return { labelW: label.width, labelH: label.height, cornerW: corner.width, cornerH: corner.height,"
                " picW: pic.width, picH: pic.height }; }"
            )
            fit_sizes = page.evaluate(measure_js)
            assert fit_sizes["labelH"] >= 10, fit_sizes
            assert fit_sizes["cornerW"] >= 4 and fit_sizes["cornerH"] >= 4, fit_sizes
            page.screenshot(path=str(ARTIFACTS / "review_4k_fit.png"))

            page.click("#zoom-actual")
            assert page.get_attribute("#stage", "data-zoom") == "actual"
            page.wait_for_function("() => Math.abs(document.querySelector('#picture').getBoundingClientRect().width - 3840) < 2")
            actual_box = page.locator("#picture").bounding_box()
            overlay_box = page.locator("#overlay").bounding_box()
            assert actual_box is not None and overlay_box is not None
            assert abs(overlay_box["x"] - actual_box["x"]) < 1.5 and abs(overlay_box["y"] - actual_box["y"]) < 1.5
            assert abs(overlay_box["width"] - actual_box["width"]) < 1.5 and abs(overlay_box["height"] - actual_box["height"]) < 1.5
            actual_sizes = page.evaluate(measure_js)
            assert 10 <= actual_sizes["labelH"] <= 24, actual_sizes
            assert 4 <= actual_sizes["cornerW"] <= 14, actual_sizes

            page.click("#zoom-fit")
            assert page.get_attribute("#stage", "data-zoom") == "fit"
            page.wait_for_function("(w) => document.querySelector('#picture').getBoundingClientRect().width < w", arg=fit_sizes["picW"] + 1)
            refit_sizes = page.evaluate(measure_js)
            assert refit_sizes["labelH"] >= 10, refit_sizes
            assert refit_sizes["cornerW"] >= 4, refit_sizes

            page.set_viewport_size({"width": 1200, "height": 900})
            page.wait_for_function("(w) => Math.abs(document.querySelector('#picture').getBoundingClientRect().width - w) > 20", arg=fit_sizes["picW"])
            resized = page.evaluate(measure_js)
            assert resized["picW"] < fit_sizes["picW"] - 20, resized
            assert resized["labelH"] >= 10, resized
            assert resized["cornerW"] >= 4, resized
            assert page_errors == []
        finally:
            context.close()
