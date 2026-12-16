(function () {
  "use strict";

  var STATUS_ZH = {
    queued: "待认领",
    in_progress: "标注中",
    pending_review: "待复核",
    rework: "待返工",
    in_progress_rework: "返工中",
    accepted: "已通过",
    discarded: "已丢弃",
    parked: "已停放"
  };
  var READONLY_NOTE = {
    accepted: "已通过：人工已接受当前修订，只读查看，不可再修改。",
    discarded: "已丢弃：人工驳回为图片不可用且 agent 已确认丢弃，只读查看。",
    parked: "已停放：超过返工上限，已退出正常队列，只读查看。",
    rework: "待返工：等待 agent 重新标注，人工暂不可操作。",
    in_progress_rework: "返工中：agent 正在重新标注，人工暂不可操作。",
    in_progress: "标注中：agent 正在标注，人工暂不可操作。",
    queued: "待认领：尚未开始标注，人工暂不可操作。"
  };
  var REASON_ZH = {
    MISSED_OBJECT: "漏标",
    EXTRA_OBJECT: "多标或误标",
    BOX_CORNER_ERROR: "角点/框不准",
    COLOR_ERROR: "颜色错误",
    VEHICLE_ERROR: "车型错误",
    IMAGE_UNUSABLE: "图片不可用",
    OTHER: "其他"
  };
  var SUB_REASON_ZH = {
    BLURRY: "模糊",
    DUPLICATE: "重复",
    NO_ARMOR: "无装甲板",
    NOT_TARGET: "非目标"
  };
  var DISCARD_ZH = {
    NO_ARMOR: "无装甲板",
    DUPLICATE: "重复",
    TOO_DEGRADED: "画面过度退化",
    NOT_TARGET: "非目标",
    OTHER: "其他"
  };
  var COLOR_ZH = { "0": "红", "1": "蓝", "2": "灰" };
  var VEHICLE_ZH = { "0": "哨兵", "1": "一号", "2": "二号", "3": "三号", "4": "四号", "5": "前哨站", "6": "基地" };
  var COLOR_CLASS = { 0: "c-red", 1: "c-blue", 2: "c-gray" };
  var COLOR_HEX = { 0: "#e5484d", 1: "#3b82f6", 2: "#9ca3af" };
  var COLOR_DASH = { 0: "", 1: "7 4", 2: "2 3" };
  var CORNER_TAGS = ["LT", "LB", "RB", "RT"];
  var SVG_NS = "http://www.w3.org/2000/svg";

  var state = {
    schema: null,
    items: [],
    total: 0,
    currentItemId: null,
    detail: null,
    overlay: true,
    zoom: "fit",
    rejectOpen: false,
    selectedReason: null,
    selectedSubs: [],
    busy: false,
    filter: { status: "pending_review", round: "", source: "", flag: "", hasWarnings: false, isEmpty: false }
  };
  var toastTimer = null;
  var reloadSeq = 0;

  function $(id) { return document.getElementById(id); }

  function el(tag, className, text) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function svgEl(tag, attrs, text) {
    var node = document.createElementNS(SVG_NS, tag);
    if (attrs) {
      Object.keys(attrs).forEach(function (k) { node.setAttribute(k, String(attrs[k])); });
    }
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function fmtTime(iso) {
    if (!iso) return "";
    return String(iso).replace("T", " ").replace("Z", "").slice(0, 19);
  }

  function showToast(message, kind) {
    var toast = $("toast");
    toast.textContent = message;
    toast.setAttribute("data-kind", kind || "info");
    toast.hidden = false;
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { toast.hidden = true; }, 8000);
  }

  async function api(path, options) {
    var opts = Object.assign({ cache: "no-store", headers: {} }, options || {});
    if (opts.body !== undefined && typeof opts.body !== "string") {
      opts.headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(opts.body);
    }
    var response = await fetch(path, opts);
    var data = null;
    try { data = await response.json(); } catch (err) { data = null; }
    if (!response.ok || (data && data.ok === false)) {
      var error = (data && data.error) ? data.error : { code: "HTTP_" + response.status, message: "请求失败", fix: "" };
      var wrapped = new Error(error.message || error.code || "请求失败");
      wrapped.code = error.code || ("HTTP_" + response.status);
      wrapped.details = error.details || {};
      wrapped.fix = error.fix || "";
      throw wrapped;
    }
    return data;
  }

  function readFilters() {
    state.filter.round = $("filter-round").value;
    state.filter.source = $("filter-source").value.trim();
    state.filter.flag = $("filter-flag").value;
    state.filter.hasWarnings = $("filter-warnings").checked;
    state.filter.isEmpty = $("filter-empty").checked;
  }

  function queryString() {
    var parts = ["status=" + encodeURIComponent(state.filter.status), "limit=100"];
    if (state.filter.round) parts.push("round=" + encodeURIComponent(state.filter.round));
    if (state.filter.source) parts.push("source=" + encodeURIComponent(state.filter.source));
    if (state.filter.flag) parts.push("flag=" + encodeURIComponent(state.filter.flag));
    if (state.filter.hasWarnings) parts.push("has_warnings=true");
    if (state.filter.isEmpty) parts.push("is_empty=true");
    return "/api/items?" + parts.join("&");
  }

  async function refreshStatus() {
    var status = await api("/api/status");
    $("project-name").textContent = status.project + " · 规范 " + status.guideline_version;
    var counts = status.counts || {};
    var tabs = document.querySelectorAll("#status-tabs .status-tab");
    for (var i = 0; i < tabs.length; i++) {
      var tab = tabs[i];
      var key = tab.getAttribute("data-status");
      var countNode = tab.querySelector("[data-count-for]");
      if (countNode) countNode.textContent = String(counts[key] || 0);
      if (key === state.filter.status) tab.classList.add("is-active");
      else tab.classList.remove("is-active");
    }
  }

  function renderItemList() {
    var list = $("item-list");
    list.textContent = "";
    for (var i = 0; i < state.items.length; i++) {
      var entry = state.items[i];
      var button = el("button", "item");
      button.type = "button";
      button.setAttribute("data-item-id", entry.item_id);
      button.setAttribute("role", "listitem");
      if (entry.item_id === state.currentItemId) button.classList.add("is-current");
      button.appendChild(el("span", "name", entry.original_name || entry.item_id));
      var badges = el("span", "badges");
      if (entry.is_rework) badges.appendChild(el("span", "badge badge-rework", "二次审查"));
      if (entry.is_empty) badges.appendChild(el("span", "badge badge-empty", "空目标"));
      if (entry.warnings_count > 0) badges.appendChild(el("span", "badge badge-warn", "告警 " + entry.warnings_count));
      var flags = entry.flags || [];
      for (var f = 0; f < flags.length; f++) badges.appendChild(el("span", "badge badge-flag", flags[f]));
      button.appendChild(badges);
      var src = entry.sources && entry.sources.length ? entry.sources[0] : null;
      var sub = "#" + String(entry.item_id).slice(0, 8) + " · " + entry.object_count + " 对象";
      if (src) sub += " · " + src.source_name;
      sub += " · " + (STATUS_ZH[entry.status] || entry.status);
      button.appendChild(el("span", "sub", sub));
      button.addEventListener("click", onItemClick);
      list.appendChild(button);
    }
    $("queue-total").textContent = "当前筛选 " + state.total + " 条";
    $("empty-state").hidden = state.items.length > 0;
  }

  async function loadItems(seq) {
    var data = await api(queryString());
    if (seq !== undefined && seq !== reloadSeq) return null;
    state.items = data.items || [];
    state.total = data.total || 0;
    renderItemList();
    return data;
  }

  function updateItemHighlight() {
    var nodes = document.querySelectorAll("#item-list .item");
    for (var i = 0; i < nodes.length; i++) {
      var id = nodes[i].getAttribute("data-item-id");
      if (id === state.currentItemId) nodes[i].classList.add("is-current");
      else nodes[i].classList.remove("is-current");
    }
  }

  function addMeta(meta, label, value) {
    meta.appendChild(el("dt", "", label));
    meta.appendChild(el("dd", "", value));
  }

  function renderDetail(detail) {
    var item = detail.item;
    var rev = detail.active_revision;
    var reviews = detail.reviews || [];
    $("panel-empty").hidden = true;
    var root = $("detail");
    root.hidden = false;
    root.setAttribute("data-item-id", item.item_id);

    $("revision-title").textContent = rev ? ("第 " + rev.revision_no + " 次提交") : "尚未提交";
    $("revision-badge").hidden = !(item.rejection_count > 0);
    var statusBadge = $("status-badge");
    statusBadge.textContent = STATUS_ZH[item.status] || item.status;
    statusBadge.setAttribute("data-status", item.status);

    var sources = detail.sources || [];
    $("item-original-name").textContent = sources.length ? sources[0].original_name : item.item_id;

    var meta = $("item-meta");
    meta.textContent = "";
    addMeta(meta, "条目", item.item_id);
    addMeta(meta, "尺寸", item.width + " × " + item.height + " px");
    addMeta(meta, "切分", item.split + "（" + (item.split_basis === "group_ranges" ? "分组规则" : "文件哈希") + "）");
    addMeta(meta, "分组", item.group_key);
    if (item.flags && item.flags.length) addMeta(meta, "分辨率标记", item.flags.join(" / "));
    if (item.discard_reason) {
      addMeta(meta, "丢弃原因", (DISCARD_ZH[item.discard_reason] || item.discard_reason) + (item.discard_note ? "（" + item.discard_note + "）" : ""));
    }
    for (var s = 0; s < sources.length; s++) {
      addMeta(meta, "来源", sources[s].source_name + " :: " + sources[s].member_path);
    }

    var objects = (rev && rev.objects) ? rev.objects : [];
    var objList = $("object-list");
    objList.textContent = "";
    if (objects.length === 0) {
      objList.appendChild(el("li", "no-objects", rev ? "空目标（0 个对象）" : "没有可显示的标注对象"));
    }
    for (var o = 0; o < objects.length; o++) {
      var obj = objects[o];
      var li = el("li", "object-item");
      li.setAttribute("data-object-index", String(o));
      var colorZ = COLOR_ZH[String(obj.color_id)] || String(obj.color_id);
      var vehicleZ = VEHICLE_ZH[String(obj.vehicle_id)] || String(obj.vehicle_id);
      li.appendChild(el("span", "obj-swatch " + (COLOR_CLASS[obj.color_id] || "c-gray"), ""));
      li.appendChild(el("span", "obj-name", colorZ + "·" + vehicleZ));
      var vs = (obj.corners || []).map(function (c) { return c.v; }).join(",");
      li.appendChild(el("span", "obj-v", "v: " + vs));
      objList.appendChild(li);
    }

    var warnings = (rev && rev.warnings) ? rev.warnings : [];
    $("warnings-block").hidden = warnings.length === 0;
    var warnUl = $("warnings");
    warnUl.textContent = "";
    for (var w = 0; w < warnings.length; w++) {
      var wn = warnings[w];
      var wprefix = (wn.object_index === undefined || wn.object_index === null) ? "" : ("对象 " + (wn.object_index + 1) + " · ");
      warnUl.appendChild(el("li", "", wprefix + wn.code + "：" + wn.message));
    }

    var notes = rev ? (rev.notes || "") : "";
    $("notes-block").hidden = !notes;
    $("agent-notes").textContent = notes;

    var lastRejection = null;
    for (var r = reviews.length - 1; r >= 0; r--) {
      if (reviews[r].decision === "rejected") { lastRejection = reviews[r]; break; }
    }
    var lr = $("last-rejection");
    if (lastRejection) {
      lr.hidden = false;
      var reasonText = REASON_ZH[lastRejection.reason_code] || lastRejection.reason_code || "";
      var subs = (lastRejection.sub_reasons || []).map(function (code) { return SUB_REASON_ZH[code] || code; }).join("、");
      $("last-rejection-reason").textContent = "原因：" + reasonText + (subs ? "（" + subs + "）" : "");
      $("last-rejection-note").textContent = lastRejection.note || "（无备注）";
      $("last-rejection-meta").textContent = "审核者 " + (lastRejection.reviewer || "local")
        + " · 修订 " + lastRejection.revision_no + " · " + fmtTime(lastRejection.created_at);
      lr.setAttribute("data-review-id", String(lastRejection.id));
    } else {
      lr.hidden = true;
      lr.removeAttribute("data-review-id");
      $("last-rejection-reason").textContent = "";
      $("last-rejection-note").textContent = "";
      $("last-rejection-meta").textContent = "";
    }

    var actionable = item.status === "pending_review";
    $("actions").hidden = !actionable;
    var ro = $("readonly-note");
    if (actionable) {
      ro.hidden = true;
      ro.textContent = "";
    } else {
      ro.hidden = false;
      ro.textContent = READONLY_NOTE[item.status] || ("当前状态 " + (STATUS_ZH[item.status] || item.status) + "，只读查看，不可审核。");
      resetRejectPanel();
    }

    var revHist = $("revision-history");
    revHist.textContent = "";
    var revisions = detail.revisions || [];
    if (revisions.length === 0) revHist.appendChild(el("li", "", "暂无提交"));
    for (var i = 0; i < revisions.length; i++) {
      var rv = revisions[i];
      var line = "第 " + rv.revision_no + " 次 · " + rv.object_count + " 对象 · " + fmtTime(rv.created_at);
      var who = [rv.actor, rv.model, rv.run_id].filter(Boolean).join(" / ");
      if (who) line += " · " + who;
      if (rv.notes) line += " · 备注：" + rv.notes;
      var itemLi = el("li", "", line);
      itemLi.setAttribute("data-revision-no", String(rv.revision_no));
      revHist.appendChild(itemLi);
    }

    var reviewHist = $("review-history");
    reviewHist.textContent = "";
    if (reviews.length === 0) reviewHist.appendChild(el("li", "", "暂无人工审核"));
    for (var j = 0; j < reviews.length; j++) {
      var rvw = reviews[j];
      var dec = rvw.decision === "accepted" ? "可用" : "不可用";
      var rline = dec;
      if (rvw.decision === "rejected") {
        rline += " · " + (REASON_ZH[rvw.reason_code] || rvw.reason_code || "");
        var subTxt = (rvw.sub_reasons || []).map(function (code) { return SUB_REASON_ZH[code] || code; }).join("、");
        if (subTxt) rline += "（" + subTxt + "）";
      }
      if (rvw.note) rline += " · " + rvw.note;
      rline += " · " + (rvw.reviewer || "local") + " · 修订 " + rvw.revision_no + " · " + fmtTime(rvw.created_at);
      reviewHist.appendChild(el("li", "review-" + rvw.decision, rline));
    }

    refreshActionButtons();
  }

  function overlayScale(item) {
    var picture = $("picture");
    var w = (item && item.width) ? item.width : 0;
    var displayed = 0;
    if (picture) {
      displayed = picture.clientWidth || picture.getBoundingClientRect().width || 0;
    }
    if (!(displayed > 0) || !(w > 0) || !isFinite(displayed) || !isFinite(w)) return 1;
    var k = displayed / w;
    return (isFinite(k) && k > 0) ? k : 1;
  }

  function scaledDash(dash, k) {
    if (!dash) return "";
    var parts = dash.split(" ");
    var out = [];
    for (var i = 0; i < parts.length; i++) {
      var v = parseFloat(parts[i]);
      if (isFinite(v)) out.push(String(v / k));
    }
    return out.join(" ");
  }

  function drawOverlay(item, objects) {
    var svg = $("overlay");
    while (svg.firstChild) svg.removeChild(svg.firstChild);
    var w = item.width;
    var h = item.height;
    var k = overlayScale(item);
    svg.setAttribute("viewBox", "0 0 " + w + " " + h);
    svg.setAttribute("preserveAspectRatio", "xMidYMid meet");
    for (var i = 0; i < objects.length; i++) {
      var obj = objects[i];
      var color = (obj.color_id === 0 || obj.color_id === 1 || obj.color_id === 2) ? obj.color_id : 2;
      var hex = COLOR_HEX[color];
      var dash = COLOR_DASH[color];
      var colorZ = COLOR_ZH[String(color)] || String(color);
      var vehicleZ = VEHICLE_ZH[String(obj.vehicle_id)] || String(obj.vehicle_id);
      var group = svgEl("g", { "class": "obj obj-" + COLOR_CLASS[color], "data-object-index": i, "data-color": color });
      var bbox = obj.bbox || [0, 0, 0, 0];
      var x = bbox[0] * w;
      var y = bbox[1] * h;
      var bw = (bbox[2] - bbox[0]) * w;
      var bh = (bbox[3] - bbox[1]) * h;
      var rectAttrs = { x: x, y: y, width: bw, height: bh, fill: "none", stroke: hex, "stroke-width": 1.5, "vector-effect": "non-scaling-stroke", "class": "obj-box" };
      if (dash) rectAttrs["stroke-dasharray"] = scaledDash(dash, k);
      group.appendChild(svgEl("rect", rectAttrs));

      var corners = obj.corners || [];
      for (var c = 0; c < corners.length && c < 4; c++) {
        var corner = corners[c];
        var cx = corner.x * w;
        var cy = corner.y * h;
        var pointAttrs = {
          cx: cx, cy: cy, r: 3.2 / k, stroke: hex, "stroke-width": 1.6, "vector-effect": "non-scaling-stroke",
          "class": "corner" + (corner.v < 2 ? " corner-low" : ""),
          "data-v": corner.v, "data-corner": CORNER_TAGS[c]
        };
        pointAttrs.fill = corner.v < 2 ? "none" : hex;
        group.appendChild(svgEl("circle", pointAttrs));
        var dx = ((c === 0 || c === 1) ? -6 : 6) / k;
        var dy = ((c === 0 || c === 3) ? -5 : 12) / k;
        group.appendChild(svgEl("text", {
          x: cx + dx, y: cy + dy, "class": "corner-tag", fill: hex, "font-size": 11 / k,
          "text-anchor": (c === 0 || c === 1) ? "end" : "start",
          stroke: "#ffffff", "stroke-width": 3 / k, "paint-order": "stroke"
        }, CORNER_TAGS[c]));
      }

      var labelY = y - 8 / k;
      if (labelY < 16 / k) labelY = y + bh + 16 / k;
      group.appendChild(svgEl("text", {
        x: Math.max(2 / k, x), y: labelY, "class": "obj-label", fill: hex, "font-size": 13 / k, "font-weight": 600,
        stroke: "#ffffff", "stroke-width": 3 / k, "paint-order": "stroke"
      }, colorZ + "·" + vehicleZ));
      svg.appendChild(group);
    }
  }

  function redrawOverlay() {
    if (!state.detail || !state.detail.item) return;
    var rev = state.detail.active_revision;
    var objects = (rev && rev.objects) ? rev.objects : [];
    drawOverlay(state.detail.item, objects);
  }

  function renderImage(detail) {
    var item = detail.item;
    var picture = $("picture");
    picture.src = "/api/items/" + encodeURIComponent(item.item_id) + "/image";
    picture.alt = item.item_id + " 规范图片";
    $("dims").textContent = item.width + "×" + item.height;
    $("stage-empty").hidden = true;
    $("stage").hidden = false;
    state.overlay = true;
    state.zoom = "fit";
    applyViewState();
  }

  function applyViewState() {
    $("stage").setAttribute("data-zoom", state.zoom);
    var overlay = $("overlay");
    if (state.overlay) overlay.removeAttribute("hidden");
    else overlay.setAttribute("hidden", "hidden");
    $("toggle-overlay").classList.toggle("is-active", state.overlay);
    $("toggle-overlay").setAttribute("aria-pressed", state.overlay ? "true" : "false");
    $("toggle-original").classList.toggle("is-active", !state.overlay);
    $("toggle-original").setAttribute("aria-pressed", state.overlay ? "false" : "true");
    $("zoom-fit").classList.toggle("is-active", state.zoom === "fit");
    $("zoom-fit").setAttribute("aria-pressed", state.zoom === "fit" ? "true" : "false");
    $("zoom-actual").classList.toggle("is-active", state.zoom === "actual");
    $("zoom-actual").setAttribute("aria-pressed", state.zoom === "actual" ? "true" : "false");
    $("zoom-readout").textContent = state.zoom === "fit" ? "适配" : "1:1";
    redrawOverlay();
  }

  function refreshActionButtons() {
    var actionable = !!(state.detail && state.detail.item && state.detail.item.status === "pending_review");
    var busy = state.busy;
    $("btn-accept").disabled = !actionable || busy;
    $("btn-reject").disabled = !actionable || busy;
    $("btn-reject-submit").disabled = !(state.rejectOpen && !!state.selectedReason) || busy || !actionable;
  }

  function syncRejectPanel() {
    var reasonBtns = document.querySelectorAll("#reason-list .reason-btn");
    for (var i = 0; i < reasonBtns.length; i++) {
      var code = reasonBtns[i].getAttribute("data-reason");
      var selected = code === state.selectedReason;
      reasonBtns[i].classList.toggle("is-selected", selected);
      reasonBtns[i].setAttribute("aria-pressed", selected ? "true" : "false");
    }
    $("sub-reasons").hidden = !(state.rejectOpen && state.selectedReason === "IMAGE_UNUSABLE");
    var chips = document.querySelectorAll("#sub-reasons .chip");
    for (var s = 0; s < chips.length; s++) {
      var sc = chips[s].getAttribute("data-sub-reason");
      chips[s].setAttribute("aria-pressed", state.selectedSubs.indexOf(sc) >= 0 ? "true" : "false");
    }
    refreshActionButtons();
  }

  function resetRejectPanel() {
    state.rejectOpen = false;
    state.selectedReason = null;
    state.selectedSubs = [];
    var panel = $("reject-panel");
    var active = document.activeElement;
    if (active && active !== document.body && panel && (active === panel || panel.contains(active))) {
      if (active.blur) active.blur();
    }
    panel.hidden = true;
    $("reject-note").value = "";
    syncRejectPanel();
  }

  function buildReasonButtons() {
    var list = $("reason-list");
    list.textContent = "";
    var reasons = (state.schema && state.schema.review_reasons) ? state.schema.review_reasons : Object.keys(REASON_ZH);
    for (var i = 0; i < reasons.length; i++) {
      var code = reasons[i];
      var btn = el("button", "reason-btn");
      btn.type = "button";
      btn.setAttribute("data-reason", code);
      btn.appendChild(el("span", "reason-key", String(i + 1)));
      btn.appendChild(document.createTextNode(REASON_ZH[code] || code));
      btn.addEventListener("click", onReasonClick);
      list.appendChild(btn);
    }
    var subWrap = $("sub-reasons");
    subWrap.textContent = "";
    var subs = (state.schema && state.schema.image_unusable_sub_reasons) ? state.schema.image_unusable_sub_reasons : Object.keys(SUB_REASON_ZH);
    for (var s = 0; s < subs.length; s++) {
      var sc = subs[s];
      var chip = el("button", "chip", SUB_REASON_ZH[sc] || sc);
      chip.type = "button";
      chip.setAttribute("data-sub-reason", sc);
      chip.setAttribute("aria-pressed", "false");
      chip.addEventListener("click", onSubReasonClick);
      subWrap.appendChild(chip);
    }
  }

  function onReasonClick(event) {
    state.selectedReason = event.currentTarget.getAttribute("data-reason");
    if (state.selectedReason !== "IMAGE_UNUSABLE") state.selectedSubs = [];
    syncRejectPanel();
  }

  function onSubReasonClick(event) {
    var code = event.currentTarget.getAttribute("data-sub-reason");
    var idx = state.selectedSubs.indexOf(code);
    if (idx >= 0) state.selectedSubs.splice(idx, 1);
    else state.selectedSubs.push(code);
    syncRejectPanel();
  }

  function canReview() {
    return !state.busy && !!(state.detail && state.detail.item && state.detail.item.status === "pending_review");
  }

  function getReviewer() {
    var name = ($("reviewer").value || "").trim();
    if (name) return name;
    try { return (localStorage.getItem("atlabel.reviewer") || "").trim() || "local"; }
    catch (err) { return "local"; }
  }

  function saveReviewer() {
    try { localStorage.setItem("atlabel.reviewer", ($("reviewer").value || "").trim()); }
    catch (err) { /* ignore storage errors */ }
  }

  function setBusy(value) {
    state.busy = value;
    refreshActionButtons();
  }

  async function selectItem(itemId, seq) {
    state.currentItemId = itemId;
    resetRejectPanel();
    var detail = await api("/api/items/" + encodeURIComponent(itemId));
    if (seq !== undefined && seq !== reloadSeq) return;
    state.detail = detail;
    updateItemHighlight();
    renderDetail(detail);
    renderImage(detail);
  }

  function clearSelection() {
    state.currentItemId = null;
    state.detail = null;
    updateItemHighlight();
    $("detail").hidden = true;
    $("detail").setAttribute("data-item-id", "");
    $("panel-empty").hidden = false;
    $("stage").hidden = true;
    $("stage-empty").hidden = false;
    $("overlay").textContent = "";
  }

  async function reloadAfterFilter() {
    var seq = ++reloadSeq;
    await refreshStatus();
    if (seq !== reloadSeq) return;
    var data = await loadItems(seq);
    if (!data || seq !== reloadSeq) return;
    if (state.items.length > 0) await selectItem(state.items[0].item_id, seq);
    else clearSelection();
  }

  async function submitReview(decision, reasonCode, subReasons, note) {
    if (!canReview()) return;
    var item = state.detail.item;
    setBusy(true);
    try {
      var payload = { decision: decision, reviewer: getReviewer(), expected_revision: item.current_revision };
      if (decision === "rejected") {
        payload.reason_code = reasonCode;
        payload.sub_reasons = subReasons || [];
        payload.note = note || null;
      }
      var result = await api("/api/items/" + encodeURIComponent(item.item_id) + "/reviews", { method: "POST", body: payload });
      await refreshStatus();
      await loadItems();
      var nextId = result.next_item_id;
      if (nextId && state.items.some(function (e) { return e.item_id === nextId; })) {
        await selectItem(nextId);
      } else if (state.items.length > 0) {
        await selectItem(state.items[0].item_id);
      } else {
        clearSelection();
      }
      showToast(decision === "accepted" ? "已标记可用" : "已标记不可用", "ok");
    } catch (err) {
      if (err.code === "REVIEW_CONFLICT") {
        await refreshStatus();
        await loadItems();
        var stillThere = state.currentItemId && state.items.some(function (e) { return e.item_id === state.currentItemId; });
        if (stillThere) {
          try { await selectItem(state.currentItemId); } catch (err2) { clearSelection(); }
        } else {
          clearSelection();
        }
        showToast("该条目已被处理或修订已变化，已刷新队列。", "error");
      } else {
        showToast("提交失败：" + (err.code || "") + " " + (err.message || ""), "error");
      }
    } finally {
      setBusy(false);
    }
  }

  async function onAccept() {
    if (!canReview()) return;
    await submitReview("accepted", null, [], null);
  }

  function openRejectPanel() {
    if (!canReview()) return;
    state.rejectOpen = true;
    state.selectedReason = null;
    state.selectedSubs = [];
    $("reject-panel").hidden = false;
    $("reject-note").value = "";
    syncRejectPanel();
    var first = document.querySelector("#reason-list .reason-btn");
    if (first) first.focus();
  }

  async function onRejectSubmit() {
    if (!canReview() || !state.selectedReason) return;
    await submitReview("rejected", state.selectedReason, state.selectedSubs.slice(), ($("reject-note").value || "").trim() || null);
  }

  function onItemClick(event) {
    var itemId = event.currentTarget.getAttribute("data-item-id");
    if (!itemId || itemId === state.currentItemId) return;
    selectItem(itemId).catch(function (err) { showToast("加载条目失败：" + (err.message || err), "error"); });
  }

  function onKeyDown(event) {
    var target = event.target;
    var tag = target && target.tagName ? target.tagName.toLowerCase() : "";
    if (tag === "input" || tag === "textarea" || tag === "select") {
      if (event.key === "Escape") { resetRejectPanel(); }
      return;
    }
    if (event.ctrlKey || event.metaKey || event.altKey) return;
    var key = event.key;
    if (state.rejectOpen) {
      if (key === "Escape") { event.preventDefault(); resetRejectPanel(); return; }
      if (key >= "1" && key <= "9") {
        var btns = document.querySelectorAll("#reason-list .reason-btn");
        var idx = parseInt(key, 10) - 1;
        if (idx >= 0 && idx < btns.length) {
          event.preventDefault();
          state.selectedReason = btns[idx].getAttribute("data-reason");
          if (state.selectedReason !== "IMAGE_UNUSABLE") state.selectedSubs = [];
          syncRejectPanel();
        }
      }
      return;
    }
    if (key === "a" || key === "A") { event.preventDefault(); onAccept(); return; }
    if (key === "r" || key === "R") { event.preventDefault(); openRejectPanel(); }
  }

  function bindEvents() {
    var tabs = document.querySelectorAll("#status-tabs .status-tab");
    for (var i = 0; i < tabs.length; i++) {
      tabs[i].addEventListener("click", function (event) {
        state.filter.status = event.currentTarget.getAttribute("data-status");
        reloadAfterFilter().catch(function (err) { showToast("刷新队列失败：" + (err.message || err), "error"); });
      });
    }
    $("filter-round").addEventListener("change", function () { readFilters(); reloadAfterFilter().catch(function (err) { showToast("刷新队列失败：" + (err.message || err), "error"); }); });
    $("filter-flag").addEventListener("change", function () { readFilters(); reloadAfterFilter().catch(function (err) { showToast("刷新队列失败：" + (err.message || err), "error"); }); });
    $("filter-warnings").addEventListener("change", function () { readFilters(); reloadAfterFilter().catch(function (err) { showToast("刷新队列失败：" + (err.message || err), "error"); }); });
    $("filter-empty").addEventListener("change", function () { readFilters(); reloadAfterFilter().catch(function (err) { showToast("刷新队列失败：" + (err.message || err), "error"); }); });
    $("filter-source").addEventListener("keydown", function (event) {
      if (event.key === "Enter") {
        event.preventDefault();
        readFilters();
        reloadAfterFilter().catch(function (err) { showToast("刷新队列失败：" + (err.message || err), "error"); });
      }
    });
    $("filter-source").addEventListener("change", function () {
      readFilters();
      reloadAfterFilter().catch(function (err) { showToast("刷新队列失败：" + (err.message || err), "error"); });
    });
    $("toggle-overlay").addEventListener("click", function () { state.overlay = true; applyViewState(); });
    $("toggle-original").addEventListener("click", function () { state.overlay = false; applyViewState(); });
    $("zoom-fit").addEventListener("click", function () { state.zoom = "fit"; applyViewState(); });
    $("zoom-actual").addEventListener("click", function () { state.zoom = "actual"; applyViewState(); });
    $("picture").addEventListener("click", function () {
      if (!state.detail) return;
      state.zoom = state.zoom === "fit" ? "actual" : "fit";
      applyViewState();
    });
    $("picture").addEventListener("load", function () { redrawOverlay(); });
    window.addEventListener("resize", function () { redrawOverlay(); });
    $("btn-accept").addEventListener("click", onAccept);
    $("btn-reject").addEventListener("click", openRejectPanel);
    $("btn-reject-submit").addEventListener("click", onRejectSubmit);
    $("btn-reject-cancel").addEventListener("click", function () { resetRejectPanel(); });
    $("reviewer").addEventListener("change", saveReviewer);
    $("reviewer").addEventListener("blur", saveReviewer);
    document.addEventListener("keydown", onKeyDown);
  }

  async function init() {
    bindEvents();
    try {
      var saved = localStorage.getItem("atlabel.reviewer");
      if (saved) $("reviewer").value = saved;
    } catch (err) { /* ignore storage errors */ }
    try {
      state.schema = await api("/api/schema");
      buildReasonButtons();
      await refreshStatus();
      await loadItems();
      if (state.items.length > 0) await selectItem(state.items[0].item_id);
      else clearSelection();
    } catch (err) {
      showToast("初始化失败：" + (err.message || err), "error");
    }
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
